# UL FRI timetabling system

Timetabling system is a web application written in Django. The main entry
point is the application `urnik_fri` which also contains settings module. 

The sample settings are separated into two parts: common and computer 
specific. New deployments should take `settings-example.py` as template and 
customize it.

All the necessary python dependencies are listed inside `requirements_development.txt`
and `requirements_production.txt`. Currently they are basically the same except 
versions are pinned in the `requirements_production.txt`. The current production
image is actually built from `requirements_development.txt` so we recommend to use
that one. 

The system dependencies can be read from the `Dockerfile`.  

## Developers

Timetabling system can be easily run under any linux system. Just install necessary
dependencies (python and system one) and run it as any other python application.

However, in order to ensure that all development environments are the same we recommend to
use Docker.

### Using Docker

In `Dockerfile` there are instructions on how to build a Docker image from this
repository. To run it we recommend running `docker compose` against
`compose-development.yaml`, which runs the database and uWSGI server and sets
some environmental variables. 

To run it execute

`docker compose -f compose-development.yaml up --build`

The command will start two docker containers: one running postgresql database 
and one running uwsgi server serving urnik.

The uWSGI server listens on port **8080**. The current source code is mounted
at **`/workspace`**, and both the container working directory and `UWSGI_CHDIR`
point there. The virtual environment at `/home/timetable/urnik/.venv` is reused
through `UV_PROJECT_ENVIRONMENT`. The other files at `/home/timetable/urnik`
are the image's build-time source snapshot, so run development commands from
`/workspace`. uWSGI reloads Python code changes automatically.

For a separate Django development server, run this from `/workspace`:

```bash
uv run python3 manage.py runserver 0.0.0.0:8000
```

That server uses port **8000**, not 8080. The devcontainer configurations forward
and label both ports. If the container was created before the working-directory
fix, recreate the web container (or rebuild the devcontainer) to apply it:

```bash
docker compose -f compose-development.yaml up -d --force-recreate web
```

Before system is operational the database and superuser must be
created using standard Django management commands. The easiest way 
to run management commands in it is to attach to the running docker
container using command similar to the one bellow.

`docker exec -it ${DOCKER_CONTAINER_ID} /bin/bash`

### Connect T3 Code to the devcontainer

Rebuild and reopen the devcontainer in VS Code. On each development container
start, the Compose startup script installs any missing T3 Code, Claude Code,
and Codex CLIs as the `timetable` user, starts `t3 serve` on container port
**3775**, then launches uWSGI. This also runs when starting or restarting the
container directly with Docker Compose. VS Code forwards port **3775** to your
computer.

1. In the devcontainer terminal, sign in to the providers you want to use:

   ```bash
   claude auth login
   codex login --device-auth
   ```

2. Run `t3 pair` in the devcontainer terminal. In the T3 Code desktop app, go
   to **Settings → Environments → Add environment** and paste the pairing URL.
   The server address is `http://127.0.0.1:3775` on your computer. If VS Code
   chose a different local port, use that port from the **Ports** panel in the
   pairing URL. Keep the port's visibility private.
3. In T3 Code, select the new environment and add **`/workspace`** as the project
   folder. Enable Claude and Codex under **Settings → Providers** if needed.

For a container that is already open, you can run
`bash .devcontainer/install-t3-tools.sh && bash .devcontainer/start-t3.sh`,
forward port **3775** in the **Ports** panel, and run
`export PATH="$HOME/.local/bin:$PATH"` to use the CLIs in that terminal.

Pairing and provider sign-ins are stored in the container's home directory and
must be redone if the container is recreated. If the server fails to start,
check `~/.local/state/t3-devcontainer/server.log` in the container.
