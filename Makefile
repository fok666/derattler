ARCH      ?= arm64                 # or x86_64; must match infra var "arch"
PLATFORM   = $(if $(filter x86_64,$(ARCH)),amd64,arm64)
FFMPEG_URL = https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-$(if $(filter x86_64,$(ARCH)),amd64,arm64)-static.tar.xz
PY_IMG     = public.ecr.aws/lambda/python:3.12
.PHONY: build test deploy clean

build: build/web.zip build/worker.zip

build/ffmpeg-$(ARCH):               # static ffmpeg with libvidstab, ~50 MB
	mkdir -p build/ff
	curl -fL $(FFMPEG_URL) | tar -xJ -C build/ff --strip-components=1
	mv build/ff/ffmpeg $@ && rm -rf build/ff

build/web.zip: web/handler.py web/index.html
	rm -f $@ && cd web && zip -q ../$@ handler.py index.html

build/worker.zip: worker/handler.py build/ffmpeg-$(ARCH)
	rm -rf $@ build/worker && mkdir build/worker && cp worker/handler.py build/worker/ && cp build/ffmpeg-$(ARCH) build/worker/ffmpeg
	cd build/worker && zip -qr ../worker.zip .

test: build/ffmpeg-$(ARCH)          # same runtime image and ffmpeg binary as production
	docker run --rm --platform linux/$(PLATFORM) -v "$(CURDIR)":/w -e FFMPEG=/w/build/ffmpeg-$(ARCH) -e AWS_DEFAULT_REGION=eu-west-1 \
	  --entrypoint sh $(PY_IMG) -c 'cd /w/web && python3.12 -m unittest -v && cd /w/worker && python3.12 -m unittest -v'

deploy: build
	cd infra && terraform init -input=false && terraform apply -var arch=$(ARCH)

clean:
	rm -rf build
