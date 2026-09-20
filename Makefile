ARCH      ?= x86_64                # or arm64; must match infra var "arch"
PLATFORM   = $(if $(filter x86_64,$(ARCH)),amd64,arm64)
FFMPEG_URL = https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-$(if $(filter x86_64,$(ARCH)),amd64,arm64)-static.tar.xz
PY_IMG     = public.ecr.aws/lambda/python:3.12
PROFILE   ?= fok666
REGION    ?= eu-west-1
SINCE     ?= 1h
GROUP     ?= /derattler/instance    # `cd infra && terraform output log_groups` lists the others
.PHONY: build test deploy logs clean sync-site sync-test-videos

build: build/web.zip build/worker.zip build/benchmark.zip

build/ffmpeg-$(ARCH):               # static ffmpeg with libvidstab, ~50 MB
	mkdir -p build/ff
	curl -fL $(FFMPEG_URL) | tar -xJ -C build/ff --strip-components=1
	mv build/ff/ffmpeg $@ && rm -rf build/ff

build/web.zip: web/handler.py presets.json
	rm -rf $@ build/web && mkdir -p build/web && cp web/handler.py presets.json build/web/
	cd build/web && zip -qr ../web.zip .

build/benchmark.zip: benchmark/handler.py
	mkdir -p build && rm -f $@ && cd benchmark && zip -q ../$@ handler.py

build/worker.zip: worker/handler.py worker/sqs_worker.py presets.json build/ffmpeg-$(ARCH) scripts/benchmark_presets.py
	rm -rf $@ build/worker && mkdir -p build/worker/scripts && cp worker/handler.py worker/sqs_worker.py presets.json build/worker/ && cp scripts/benchmark_presets.py build/worker/scripts/ && cp build/ffmpeg-$(ARCH) build/worker/ffmpeg
	cd build/worker && zip -qr ../worker.zip .

test: build/ffmpeg-$(ARCH)          # same runtime image and ffmpeg binary as production
	docker run --rm --platform linux/$(PLATFORM) -v "$(CURDIR)":/w -e FFMPEG=/w/build/ffmpeg-$(ARCH) -e AWS_DEFAULT_REGION=eu-west-1 \
	  --entrypoint sh $(PY_IMG) -c 'cd /w/web && python3.12 -m unittest -v && cd /w/worker && python3.12 -m unittest -v'

sync-site:
	aws --profile $(PROFILE) --region $(REGION) s3 sync site/ s3://$$(cd infra && terraform output -raw bucket)/site/
	aws --profile $(PROFILE) --region $(REGION) cloudfront create-invalidation --distribution-id $$(cd infra && terraform output -raw cloudfront_id) --paths "/*"

sync-test-videos:
	aws --profile $(PROFILE) --region $(REGION) s3 sync tests/ s3://$$(cd infra && terraform output -raw bucket)/test-videos/ --exclude "*" --include "*_003.mp4"

deploy: build
	cd infra && terraform init -input=false && terraform apply -var arch=$(ARCH)

logs:                               # follow the spot-instance log: make logs [SINCE=10m] [GROUP=/aws/lambda/derattler-worker]
	cd infra && eval "$$(terraform output -raw logs_command) $(GROUP) --since $(SINCE) --follow"

clean:
	rm -rf build
