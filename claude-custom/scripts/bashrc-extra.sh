# --- sbx personal shell config (appended to ~/.bashrc at build) ---
# Interactive-only bits go here. Anything that must also work outside an
# interactive shell belongs elsewhere: env vars as ENV in the Dockerfile,
# commands as executables in bin/ (they land on PATH via /opt/sbx/bin).

alias gca='git commit --amend --no-edit'

# sbx passes the host's TZ in; shells stay on the image's UTC like the agent
# (see ENTRYPOINT in the dockerfile).
unset TZ
