ARCH      ?= x86_64                # or arm64; must match infra var "arch"
PLATFORM   = $(if $(filter x86_64,$(ARCH)),amd64,arm64)
FFMPEG_URL = https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-$(if $(filter x86_64,$(ARCH)),amd64,arm64)-static.tar.xz
PY_IMG     = public.ecr.aws/lambda/python:3.12
SINCE     ?= 1h
GROUP     ?= /derattler/instance    # `cd infra && terraform output log_groups` lists the others
.PHONY: build test deploy logs clean

build: build/web.zip build/worker.zip

build/ffmpeg-$(ARCH):               # static ffmpeg with libvidstab, ~50 MB
	mkdir -p build/ff
	curl -fL $(FFMPEG_URL) | tar -xJ -C build/ff --strip-components=1
	mv build/ff/ffmpeg $@ && rm -rf build/ff

build/web.zip: web/handler.py web/index.html web/presets.js presets.json
	rm -f $@ && cp presets.json web/ && cd web && zip -q ../$@ handler.py index.html presets.js presets.json && rm -f web/presets.json

build/worker.zip: worker/handler.py presets.json build/ffmpeg-$(ARCH)
	rm -rf $@ build/worker && mkdir build/worker && cp worker/handler.py presets.json build/worker/ && cp build/ffmpeg-$(ARCH) build/worker/ffmpeg
	cd build/worker && zip -qr ../worker.zip .

test: build/ffmpeg-$(ARCH)          # same runtime image and ffmpeg binary as production
	docker run --rm --platform linux/$(PLATFORM) -v "$(CURDIR)":/w -e FFMPEG=/w/build/ffmpeg-$(ARCH) -e AWS_DEFAULT_REGION=eu-west-1 \
	  --entrypoint sh $(PY_IMG) -c 'cd /w/web && python3.12 -m unittest -v && cd /w/worker && python3.12 -m unittest -v'

deploy: build
	cd infra && terraform init -input=false && terraform apply -var arch=$(ARCH)

logs:                               # follow the spot-instance log: make logs [SINCE=10m] [GROUP=/aws/lambda/derattler-worker]
	cd infra && eval "$$(terraform output -raw logs_command) $(GROUP) --since $(SINCE) --follow"

clean:
	rm -rf build
