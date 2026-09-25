"""SQS-driven concurrent worker daemon for EC2 instances.

Usage: python3 sqs_worker.py <queue_url> <bucket> <region>

Polls SQS for jobs, runs up to os.cpu_count() jobs concurrently via
ProcessPoolExecutor, pins each job to a CPU core, and self-terminates
after an idle period.
"""
import json, os, shutil, signal, sys, tempfile, threading, time
from concurrent.futures import ProcessPoolExecutor, Future

import boto3
import handler

IDLE_POLLS_BEFORE_SHUTDOWN = 2  # 2 × 20s long-poll = ~40s idle before exit
JOB_DEADLINE_S = 21600  # 6 hours, matches the original timeout
VISIBILITY_EXTEND_S = 300  # extend by 5 min
VISIBILITY_EXTEND_INTERVAL_S = 240  # every 4 min
HEARTBEAT_INTERVAL_S = 60


class CpuAllocator:
    """Thread-safe allocator for CPU core IDs."""

    def __init__(self, count):
        self._free = set(range(count))
        self._lock = threading.Lock()

    def allocate(self):
        with self._lock:
            if not self._free:
                return None
            return self._free.pop()

    def release(self, cpu_id):
        with self._lock:
            self._free.add(cpu_id)

    def available(self):
        with self._lock:
            return len(self._free)


def _extend_visibility(sqs, queue_url, receipt_handle, stop_event):
    """Background thread: extend SQS message visibility every 4 minutes."""
    while not stop_event.wait(VISIBILITY_EXTEND_INTERVAL_S):
        try:
            sqs.change_message_visibility(
                QueueUrl=queue_url,
                ReceiptHandle=receipt_handle,
                VisibilityTimeout=VISIBILITY_EXTEND_S,
            )
        except Exception as e:
            handler._log(f"visibility extend failed: {e}")


def _heartbeat(s3, bucket, job_id, stop_event):
    """Background thread: put heartbeat marker to S3 every 60 seconds."""
    while not stop_event.wait(HEARTBEAT_INTERVAL_S):
        try:
            s3.put_object(Bucket=bucket, Key=f"out/{job_id}/heartbeat", Body=b"")
        except Exception as e:
            handler._log(f"heartbeat failed for {job_id}: {e}")


def process_job(msg, cpu_id, queue_url, bucket, region):
    """Process a single SQS message: download, stabilize, upload. Runs in a child process."""
    # CPU affinity and priority
    try:
        os.sched_setaffinity(0, {cpu_id})
    except (AttributeError, OSError) as e:
        handler._log(f"sched_setaffinity({cpu_id}) failed: {e}")
    try:
        os.nice(1)
    except OSError:
        pass

    body = json.loads(msg["Body"])
    job_id = body["job_id"]
    key = body["key"]
    receipt_handle = msg["ReceiptHandle"]

    s3 = boto3.client("s3", region_name=region)
    sqs = boto3.client("sqs", region_name=region)

    filename = os.path.basename(key)
    if filename.startswith("meta_") or filename == "profiles.json" or filename.endswith(".json"):
        handler._log(f"job {job_id}: skipping non-video key {key}")
        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt_handle)
        return

    stop = threading.Event()
    vis_thread = threading.Thread(target=_extend_visibility, args=(sqs, queue_url, receipt_handle, stop), daemon=True)
    hb_thread = threading.Thread(target=_heartbeat, args=(s3, bucket, job_id, stop), daemon=True)
    vis_thread.start()
    hb_thread.start()

    workdir = os.path.join(tempfile.gettempdir(), f"{job_id}-{cpu_id}")
    os.makedirs(workdir, exist_ok=True)
    ext = os.path.splitext(key)[1]
    src = f"{workdir}/in{ext}"
    out = f"{workdir}/stabilized.mp4"
    preview = f"{workdir}/preview.mp4"
    outp = f"out/{job_id}/"

    try:
        # Clear any stale error.txt for this job so retries don't falsely report failure
        try:
            s3.delete_object(Bucket=bucket, Key=outp + "error.txt")
        except Exception:
            pass

        handler._log(f"job {job_id}: downloading s3://{bucket}/{key} (cpu={cpu_id})")
        s3.download_file(bucket, key, src)

        meta = s3.head_object(Bucket=bucket, Key=key).get("Metadata", {})
        downscale = meta.get("downscale") == "1080p"
        mode = meta.get("mode", "full")
        deadline = time.monotonic() + JOB_DEADLINE_S

        if mode == "preview":
            start_s = meta.get("sample-start")
            if start_s is not None and start_s != "":
                try:
                    start_s = float(start_s)
                except ValueError:
                    start_s = None
            else:
                start_s = None

            # Check if custom profiles manifest exists under out/{job_id}/profiles.json (or in/{job_id}/profiles.json)
            profiles = None
            for job_profiles_key in (f"out/{job_id}/profiles.json", f"in/{job_id}/profiles.json"):
                try:
                    prof_obj = s3.get_object(Bucket=bucket, Key=job_profiles_key)
                    profiles = json.loads(prof_obj["Body"].read().decode())
                    if profiles:
                        break
                except Exception:
                    profiles = None

            if not profiles:
                profiles_raw = meta.get("profiles", "handheld,mild,action")
                profiles = [p.strip() for p in profiles_raw.split(",") if p.strip()]

            handler._log(f"job {job_id}: generating previews for profiles (start={start_s})")
            handler.generate_previews(src, workdir, outp, bucket, profiles, downscale=downscale,
                                     start_s=start_s, deadline=deadline, s3=s3)
            handler._log(f"job {job_id}: done")
        else:
            engine = meta.get("engine", "vidstab")
            if engine == "deshake":
                deshake_params = None
                if "params" in meta:
                    try:
                        deshake_params = json.loads(meta["params"])
                    except Exception as e:
                        handler._log(f"job {job_id}: bad deshake metadata: {e}")
                handler.stabilize_deshake(src, out, preview, deadline, downscale=downscale, params=deshake_params)
            else:
                vidstab = None
                if "vidstab" in meta:
                    try:
                        vidstab = json.loads(meta["vidstab"])
                    except Exception as e:
                        handler._log(f"job {job_id}: bad vidstab metadata: {e}")
                elif "params" in meta:
                    try:
                        vidstab = json.loads(meta["params"])
                    except Exception as e:
                        pass
                handler.stabilize(src, out, preview, deadline, downscale=downscale, vidstab=vidstab)

            handler._log(f"job {job_id}: uploading results")
            for f in (out, preview):
                s3.upload_file(f, bucket, outp + os.path.basename(f), ExtraArgs={"ContentType": "video/mp4"})
            handler._log(f"job {job_id}: done")
    except Exception as e:
        handler._log(f"job {job_id}: failed: {str(e)[-500:]}")
        s3.put_object(Bucket=bucket, Key=outp + "error.txt", Body=str(e).encode()[:4000])
    finally:
        stop.set()
        vis_thread.join(timeout=5)
        hb_thread.join(timeout=5)
        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt_handle)
        shutil.rmtree(workdir, ignore_errors=True)


def main(queue_url, bucket, region):
    ncpus = os.cpu_count() or 1
    handler._log(f"sqs_worker starting: {ncpus} CPUs, queue={queue_url}")
    cpus = CpuAllocator(ncpus)
    sqs = boto3.client("sqs", region_name=region)

    idle_count = 0
    futures = {}  # Future -> (cpu_id, job_id)
    active_jobs = set()

    with ProcessPoolExecutor(max_workers=ncpus) as pool:
        while True:
            # Reap completed futures
            done = [f for f in futures if f.done()]
            for f in done:
                cpu_id, job_id = futures.pop(f)
                if job_id:
                    active_jobs.discard(job_id)
                cpus.release(cpu_id)
                try:
                    f.result()  # propagate logging of any unhandled exception
                except Exception as e:
                    handler._log(f"worker process error: {e}")

            avail = cpus.available()
            if avail == 0:
                # All CPUs busy; wait briefly for a slot to free
                time.sleep(1)
                continue

            try:
                resp = sqs.receive_message(
                    QueueUrl=queue_url,
                    MaxNumberOfMessages=min(avail, 10),
                    WaitTimeSeconds=20,
                )
            except Exception as e:
                handler._log(f"sqs receive error: {e}")
                time.sleep(5)
                continue

            msgs = resp.get("Messages", [])
            if not msgs:
                if not futures:  # no in-flight jobs either
                    idle_count += 1
                    handler._log(f"queue empty, idle {idle_count}/{IDLE_POLLS_BEFORE_SHUTDOWN}")
                    if idle_count >= IDLE_POLLS_BEFORE_SHUTDOWN:
                        handler._log("idle threshold reached, shutting down")
                        break
                continue

            idle_count = 0
            for msg in msgs:
                try:
                    body = json.loads(msg["Body"])
                    job_id = body.get("job_id")
                except Exception:
                    job_id = None

                if job_id and job_id in active_jobs:
                    handler._log(f"job {job_id}: already active on this worker, deleting duplicate message")
                    try:
                        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=msg["ReceiptHandle"])
                    except Exception as e:
                        handler._log(f"failed to delete duplicate message for {job_id}: {e}")
                    continue

                cpu_id = cpus.allocate()
                if cpu_id is None:
                    # Shouldn't happen since we limited MaxNumberOfMessages to avail,
                    # but be safe — the message will become visible again after timeout
                    handler._log("no free CPU for message, skipping")
                    break
                if job_id:
                    active_jobs.add(job_id)
                fut = pool.submit(process_job, msg, cpu_id, queue_url, bucket, region)
                futures[fut] = (cpu_id, job_id)

    handler._log("sqs_worker exiting")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        print(f"usage: {sys.argv[0]} <queue_url> <bucket> <region>", file=sys.stderr)
        sys.exit(1)
    main(sys.argv[1], sys.argv[2], sys.argv[3])
