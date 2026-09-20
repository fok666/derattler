"""
derattler - Benchmark Lambda Dispatcher
Receives trigger events (from GitHub Actions or CLI) and launches an EC2 Spot instance
running benchmark_presets.py, publishing results to S3 and invalidating CloudFront.
"""
import datetime as dt, json, os, secrets, sys, time

BENCHMARK_USER_DATA = r"""#!/bin/bash
log(){{ echo "[$(date -u +%H:%M:%SZ)] derattler-benchmark: $*"; }}
trap 'log "shutting down instance"; sleep 10; shutdown -h now' EXIT
export AWS_DEFAULT_REGION={region}
B={bucket}
RUN_ID="{run_id}"
T0=$SECONDS

cd /tmp || exit 1
log "starting benchmark run $RUN_ID"

dnf install -y -q amazon-cloudwatch-agent >/dev/null 2>&1 &&
  amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -s -c ssm:{cw_param} >/dev/null ||
  log "cloudwatch agent not available; logs stay local in /var/log/cloud-init-output.log"

log "downloading worker package s3://$B/code/worker.zip"
aws s3 cp --no-progress s3://$B/code/worker.zip worker.zip && python3 -m zipfile -e worker.zip . && chmod +x ffmpeg
export FFMPEG=/tmp/ffmpeg

log "syncing test videos from s3://$B/test-videos/"
mkdir -p tests
aws s3 sync --no-progress s3://$B/test-videos/ tests/

mkdir -p comparisons
touch hb
(while true; do aws s3 cp hb s3://$B/site/benchmarks/heartbeat >/dev/null 2>&1; sleep 60; done) &

log "executing benchmark_presets.py"
python3 scripts/benchmark_presets.py {cli_args} --out-dir /tmp/comparisons 2>&1 | tee /tmp/benchmark.log
RC=${{PIPESTATUS[0]}}

if [ $RC -eq 0 ]; then
  log "benchmark succeeded; uploading results to s3://$B/benchmarks/ and s3://$B/site/benchmarks/"
  aws s3 sync --no-progress /tmp/comparisons/ s3://$B/benchmarks/ --cache-control "public, max-age=3600"
  aws s3 sync --no-progress /tmp/comparisons/ s3://$B/benchmarks/history/$RUN_ID/
  aws s3 sync --no-progress /tmp/comparisons/ s3://$B/site/benchmarks/ --cache-control "public, max-age=3600"
  aws s3 sync --no-progress /tmp/comparisons/ s3://$B/site/benchmarks/history/$RUN_ID/
  
  # Status update
  echo '{{"status": "done", "run_id": "'"$RUN_ID"'", "completed_at": "'"$(date -u +%Y-%m-%dT%H:%M:%SZ)"'", "duration_s": '"$((SECONDS-T0))"'}}' > /tmp/status.json
  aws s3 cp --no-progress /tmp/status.json s3://$B/benchmarks/status.json --content-type "application/json"
  aws s3 cp --no-progress /tmp/status.json s3://$B/site/benchmarks/status.json --content-type "application/json"
  
  if [ -n "{cf_dist_id}" ] && [ "{cf_dist_id}" != "None" ]; then
    log "invalidating CloudFront cache for /benchmarks/*"
    aws cloudfront create-invalidation --distribution-id {cf_dist_id} --paths "/benchmarks/*" >/dev/null 2>&1 || true
  fi
  log "finished in $((SECONDS-T0)) s"
else
  log "benchmark failed with code $RC"
  echo '{{"status": "failed", "run_id": "'"$RUN_ID"'", "error_code": '"$RC"', "failed_at": "'"$(date -u +%Y-%m-%dT%H:%M:%SZ)"'"}}' > /tmp/status.json
  aws s3 cp --no-progress /tmp/status.json s3://$B/benchmarks/status.json --content-type "application/json"
  aws s3 cp --no-progress /tmp/status.json s3://$B/site/benchmarks/status.json --content-type "application/json"
  tail -n 200 /tmp/benchmark.log | aws s3 cp --no-progress - s3://$B/benchmarks/error.txt
  tail -n 200 /tmp/benchmark.log | aws s3 cp --no-progress - s3://$B/site/benchmarks/error.txt
fi
"""


def render_user_data(bucket, run_id, duration=None, workers=None, presets=None, segments=None,
                     cw_param="", log_group="", cf_dist_id="", region="eu-west-1"):
    args = []
    if duration:
        args.append(f"--duration {float(duration)}")
    if workers:
        args.append(f"--workers {int(workers)}")
    if presets:
        p_list = presets if isinstance(presets, list) else presets.split()
        if p_list and p_list != ["all"]:
            args.append(f"--presets {' '.join(p_list)}")
    if segments:
        s_list = segments if isinstance(segments, list) else segments.split()
        if s_list and s_list != ["all"]:
            paths = [s if s.startswith("tests/") else f"tests/{s}" for s in s_list]
            args.append(f"--inputs {' '.join(paths)}")

    cli_args = " ".join(args)
    return BENCHMARK_USER_DATA.format(
        region=region,
        bucket=bucket,
        run_id=run_id,
        cw_param=cw_param,
        log_group=log_group,
        cf_dist_id=cf_dist_id,
        cli_args=cli_args
    )


def launch_benchmark(params=None):
    import boto3
    params = params or {}
    bucket = os.environ["BUCKET"]
    region = os.environ.get("AWS_REGION", "eu-west-1")
    cw_param = os.environ.get("CW_CONFIG_PARAM", "/derattler/cwagent-config")
    log_group = os.environ.get("LOG_GROUP", "/derattler/benchmark")
    inst_profile = os.environ.get("INSTANCE_PROFILE_ARN", "")
    sec_group = os.environ.get("SECURITY_GROUP_ID", "")
    cf_dist_id = os.environ.get("CLOUDFRONT_DISTRIBUTION_ID", "")
    cf_domain = os.environ.get("CLOUDFRONT_DOMAIN", "")

    run_id = f"benchmark-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(2)}"
    inst_type = params.get("instance_type") or os.environ.get("INSTANCE_TYPE", "r8a.xlarge")

    s3 = boto3.client("s3")
    ec2 = boto3.client("ec2")

    # Put launching status
    status_doc = {
        "status": "launching",
        "run_id": run_id,
        "instance_type": inst_type,
        "launched_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    }
    s3.put_object(Bucket=bucket, Key="site/benchmarks/status.json",
                  Body=json.dumps(status_doc).encode(), ContentType="application/json")

    user_data = render_user_data(
        bucket=bucket,
        run_id=run_id,
        duration=params.get("duration"),
        workers=params.get("workers", 4),
        presets=params.get("presets"),
        segments=params.get("segments"),
        cw_param=cw_param,
        log_group=log_group,
        cf_dist_id=cf_dist_id,
        region=region
    )

    req = dict(
        ImageId="resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64",
        InstanceType=inst_type,
        MinCount=1,
        MaxCount=1,
        UserData=user_data,
        IamInstanceProfile={"Arn": inst_profile} if inst_profile else {},
        SecurityGroupIds=[sec_group] if sec_group else [],
        InstanceInitiatedShutdownBehavior="terminate",
        MetadataOptions={"HttpTokens": "required"},
        BlockDeviceMappings=[{"DeviceName": "/dev/xvda", "Ebs": {"VolumeSize": 30, "VolumeType": "gp3", "DeleteOnTermination": True}}],
        TagSpecifications=[{"ResourceType": "instance", "Tags": [{"Key": "Name", "Value": f"derattler-{run_id}"}, {"Key": "derattler-run", "Value": run_id}]}],
    )
    if not req["IamInstanceProfile"]:
        del req["IamInstanceProfile"]
    if not req["SecurityGroupIds"]:
        del req["SecurityGroupIds"]

    try:
        r = ec2.run_instances(**req, InstanceMarketOptions={"MarketType": "spot", "SpotOptions": {"SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate"}})
    except Exception as e:
        print(f"warning: spot request failed ({e}), falling back to on-demand", flush=True)
        r = ec2.run_instances(**req)

    instance_id = r["Instances"][0]["InstanceId"]
    cloudfront_url = f"https://{cf_domain}/benchmarks/comparison_viewer.html" if cf_domain else ""

    return {
        "status": "launched",
        "run_id": run_id,
        "instance_id": instance_id,
        "instance_type": inst_type,
        "cloudfront_url": cloudfront_url,
        "log_command": f"aws logs tail {log_group} --log-stream-names {instance_id} --follow"
    }


def handler(event, context):
    return launch_benchmark(event)
