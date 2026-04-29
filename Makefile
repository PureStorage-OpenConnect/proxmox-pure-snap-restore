# Convenience wrappers around the common workflows. All targets are
# safe to run repeatedly; nothing here mutates production state without
# an explicit target name.

# Image coordinates -- override on the command line, e.g.:
#   make push REGISTRY=ghcr.io/alice TAG=v0.2.1
REGISTRY ?= ghcr.io/purestorage-openconnect
BACKEND_IMAGE  ?= $(REGISTRY)/proxmox-pure-snap-restore-backend
FRONTEND_IMAGE ?= $(REGISTRY)/proxmox-pure-snap-restore-frontend
TAG ?= dev

# Remote container host for `make deploy-remote`. This is the box that
# runs the docker stack (NOT a Proxmox node). Override per environment:
#   make deploy-remote REMOTE_HOST=root@docker-host.example.com
REMOTE_HOST ?= root@docker-host.example.com
REMOTE_DIR  ?= /opt/proxmox-pure-snap-restore

.PHONY: help test test-backend lint frontend-build \
        build build-backend build-frontend \
        push push-backend push-frontend \
        up down restart logs ps health \
        deploy-remote upgrade-remote tarball clean

help:
	@echo "Targets:"
	@echo "  test             - run backend pytest in the test image"
	@echo "  lint             - ruff + mypy in the test image"
	@echo "  frontend-build   - npm run build in a node container"
	@echo "  build            - build both runtime images locally (TAG=$(TAG))"
	@echo "  push             - push both images to $(REGISTRY) (TAG=$(TAG))"
	@echo "  up / down        - docker compose up -d / down (dev compose)"
	@echo "  restart          - down + up + logs"
	@echo "  logs             - tail backend + frontend logs"
	@echo "  ps / health      - container state / /api/health probe"
	@echo "  tarball          - repo.tar.gz for deploy/remote_deploy.sh"
	@echo "  deploy-remote    - rsync + remote_deploy.sh on REMOTE_HOST"
	@echo "  upgrade-remote   - pull latest images and restart on REMOTE_HOST"

# ---------------------------------------------------------------- tests
test test-backend:
	docker build --target test -t pps-backend-test ./backend
	docker run --rm pps-backend-test

lint:
	docker build --target test -t pps-backend-test ./backend
	docker run --rm pps-backend-test sh -c "ruff check app tests && mypy app"

frontend-build:
	docker run --rm -v "$(CURDIR)/frontend":/app -w /app node:20-alpine \
		sh -c "npm install --no-audit --no-fund && npm run build"

# ------------------------------------------------------------- build/push
build: build-backend build-frontend

build-backend:
	docker build --target runtime -t $(BACKEND_IMAGE):$(TAG) ./backend

build-frontend:
	docker build -t $(FRONTEND_IMAGE):$(TAG) ./frontend

push: push-backend push-frontend

push-backend:
	docker push $(BACKEND_IMAGE):$(TAG)

push-frontend:
	docker push $(FRONTEND_IMAGE):$(TAG)

# ------------------------------------------------------ local dev compose
up:
	docker compose up -d --build

down:
	docker compose down

restart: down up logs

logs:
	docker compose logs -f --tail=80

ps:
	docker compose ps

health:
	curl -sk https://localhost:8443/api/health || curl -s http://localhost:8000/api/health

# -------------------------------------------------------- remote deploy
tarball:
	tar --exclude=.git --exclude=node_modules --exclude=.venv \
	    --exclude=data --exclude=dist --exclude=__pycache__ \
	    -czf repo.tar.gz .

deploy-remote: tarball
	scp repo.tar.gz deploy/install_docker.sh deploy/remote_deploy.sh \
	    $(REMOTE_HOST):/tmp/
	ssh $(REMOTE_HOST) "bash /tmp/remote_deploy.sh"

upgrade-remote:
	ssh $(REMOTE_HOST) "cd $(REMOTE_DIR) && bash deploy/upgrade.sh"

clean:
	rm -f repo.tar.gz
