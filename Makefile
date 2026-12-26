MEDIA_LINKS = docker exec -i qbittorrent python3 -
MEDIA_ROOT = /mnt/media_pool/arr
FFMPEG_BOX = docker run --rm -i --init --network none --entrypoint bash

# Passed through the environment so quotes and spaces in file names are safe.
export TARGET AUDIO OUTPUT

.DEFAULT_GOAL := help
.PHONY: help media-check media-relink media-delete media-delete-exe media-audio media-test

help: ## Show this help
	@awk -F ':.*## ' '/^[a-z-]+:.*## / {printf "  make %-17s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

media-check: ## Dry-run: report duplicates, leftovers and fake .exe files
	@$(MEDIA_LINKS) < scripts/media_links.py

media-relink: ## Replace byte-identical copies with hardlinks (no content lost)
	@$(MEDIA_LINKS) --apply relink < scripts/media_links.py

media-delete: ## PERMANENTLY delete leftovers in section 2 of media-check (asks first)
	@$(MEDIA_LINKS) < scripts/media_links.py | sed -n '/^== 2/,/^== 3/{/^== 3/d;p;}'
	@printf 'Permanently delete the torrent files above? Type "delete" to continue: '; \
	read answer; [ "$$answer" = delete ] || { echo Aborted; exit 1; }
	@$(MEDIA_LINKS) --apply delete < scripts/media_links.py

media-delete-exe: ## PERMANENTLY delete fake .exe files and their torrents (asks first)
	@$(MEDIA_LINKS) < scripts/media_links.py | sed -n '/^== 6/,/^$$/p'
	@printf 'Permanently delete these files and their torrents? Type "delete" to continue: '; \
	read answer; [ "$$answer" = delete ] || { echo Aborted; exit 1; }
	@$(MEDIA_LINKS) --apply exe < scripts/media_links.py

media-audio: ## Add TV-friendly audio to DTS/TrueHD files: TARGET=path [AUDIO=eac3|ac3|aac] [OUTPUT=replace|folder]
	@[ -n "$$TARGET" ] || { \
	  echo 'make media-audio TARGET="/arr/media/movies/Some Movie (2020)"                  show the plan only'; \
	  echo 'make media-audio TARGET="..." OUTPUT=/arr/converted            write new files there'; \
	  echo 'make media-audio TARGET="..." AUDIO=ac3 OUTPUT=replace         swap the originals'; exit 1; }
	@$(FFMPEG_BOX) --user 3000:3000 -v $(MEDIA_ROOT):/arr linuxserver/jellyfin:latest \
	  -s -- "$$TARGET" "$$AUDIO" "$$OUTPUT" < scripts/audio_compat.sh

media-test: ## Test the scripts on temporary files
	@python3 -B scripts/test_media_links.py
	@tar -C scripts -cf - audio_compat.sh test_audio_compat.sh | $(FFMPEG_BOX) linuxserver/jellyfin:latest \
	  -c 'tar -C /tmp -xf - && bash /tmp/test_audio_compat.sh'
