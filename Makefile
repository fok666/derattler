FFMPEG_URL = https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-arm64-static.tar.xz
PY_IMG     = public.ecr.aws/lambda/python:3.12
.PHONY: build test deploy clean

build: build/web.zip build/worker.zip

build/ffmpeg:                       # static arm64 ffmpeg with libvidstab, ~51 MB
	mkdir -p build/ff
	curl -fL $(FFMPEG_URL) | tar -xJ -C build/ff --strip-components=1
	mv build/ff/ffmpeg $@ && rm -rf build/ff

build/web.zip: web/handler.py web/index.html
	rm -f $@ && cd web && zip -q ../$@ handler.py index.html

build/worker.zip: worker/handler.py build/ffmpeg
	rm -f $@ && zip -qj $@ worker/handler.py build/ffmpeg

test: build/ffmpeg                  # same runtime image and ffmpeg binary as production
	docker run --rm --platform linux/arm64 -v "$(CURDIR)":/w -e FFMPEG=/w/build/ffmpeg -e AWS_DEFAULT_REGION=eu-west-1 \
	  --entrypoint sh $(PY_IMG) -c 'cd /w/web && python3.12 -m unittest -v && cd /w/worker && python3.12 -m unittest -v'

deploy: build
	cd infra && terraform init -input=false && terraform apply

clean:
	rm -rf build
