"""Lance install.sh / uninstall.sh (Linux) ou install.ps1 / uninstall.ps1 (Windows) avec les droits administrateur, en tâche de fond.

Utilisé par l'assistant d'installation d'Odoo :
    python run_privileged.py <mode> <compte> <journal> KEY=VALUE...   (mot de passe sur l'entrée standard)

mode « windows » : PowerShell (Odoo doit tourner en administrateur, ex. service Windows) ;
mode « root » : Odoo tourne déjà en root ; « sudo » : l'utilisateur d'Odoo a le droit sudo ;
« su » : on se connecte au compte administrateur indiqué puis on passe par sudo.
Le mot de passe n'est jamais écrit : il est masqué dans le journal, qui se termine par « __EXIT__ <code> ».
"""
import os
import re
import shlex
import subprocess
import sys
import time

SUDO_PROMPT = "[primetech-sudo]"
# Invite de mot de passe de su (anglais, français, allemand, espagnol…).
SU_PROMPT = re.compile(r"(password|mot de passe|passwort|contraseña|senha)[^:\n]*:\s*$", re.IGNORECASE)
TIMEOUT = 30 * 60


def run_windows(log_path, env_args):
    """Windows : install.ps1 avec les paramètres passés en KEY=VALUE."""
    params = dict(arg.split("=", 1) for arg in env_args)
    uninstall = params.get("ACTION") == "uninstall"
    names = {"BRIDGE_DIR": "BridgeDir", "SERVICE": "Service", "NSSM": "Nssm"} if uninstall else \
        {"BRIDGE_DIR": "BridgeDir", "SERVICE": "Service", "PORT": "Port", "NSSM": "Nssm"}
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uninstall.ps1" if uninstall else "install.ps1")
    argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script]
    for key, value in params.items():
        if key in names and value:
            argv += ["-%s" % names[key], value]
    if uninstall and params.get("REMOVE_NODE") == "1":
        argv.append("-RemoveNode")
    with open(log_path, "w", encoding="utf-8", buffering=1) as log:
        try:
            process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            log.write("ERREUR : PowerShell introuvable (%s).\n__EXIT__ 1\n" % exc)
            return
        started = time.time()
        for raw in process.stdout:
            line = raw.decode("utf-8") if _is_utf8(raw) else raw.decode("cp1252", "replace")
            log.write(line.replace("\r\n", "\n"))
            if time.time() - started > TIMEOUT:
                process.kill()
                log.write("\nERREUR : installation interrompue (plus de %s minutes).\n" % (TIMEOUT // 60))
                break
        log.write("\n__EXIT__ %s\n" % process.wait())


def _is_utf8(raw):
    try:
        raw.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def main():
    mode, login, log_path = sys.argv[1:4]
    env_args = [arg for arg in sys.argv[4:] if re.match(r"^[A-Z_]+=", arg)]
    password = sys.stdin.readline().rstrip("\n")
    if mode == "windows":
        run_windows(log_path, env_args)
        return
    import pty
    import select
    action = dict(arg.split("=", 1) for arg in env_args).get("ACTION")
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uninstall.sh" if action == "uninstall" else "install.sh")
    command = "env %s bash %s" % (" ".join(shlex.quote(arg) for arg in env_args), shlex.quote(script))
    if mode == "root":
        argv = ["bash", "-c", command]
    elif mode == "sudo":
        argv = ["sudo", "-S", "-p", SUDO_PROMPT, "bash", "-c", command]
    else:
        argv = ["su", "-", login, "-c", "sudo -S -p %s bash -c %s" % (shlex.quote(SUDO_PROMPT), shlex.quote(command))]

    with open(log_path, "w", encoding="utf-8", buffering=1) as log:
        pid, fd = pty.fork()
        if pid == 0:
            os.environ["LC_ALL"] = os.environ["LANG"] = "C.UTF-8"
            os.execvp(argv[0], argv)
        buffer, answered, started = "", 0, time.time()
        while True:
            if time.time() - started > TIMEOUT:
                os.kill(pid, 9)
                log.write("\nERREUR : installation interrompue (plus de %s minutes).\n" % (TIMEOUT // 60))
                break
            ready, _, _ = select.select([fd], [], [], 1)
            if not ready:
                continue
            try:
                chunk = os.read(fd, 4096).decode("utf-8", "replace")
            except OSError:
                break
            if not chunk:
                break
            buffer = (buffer + chunk)[-500:]
            if password:
                chunk = chunk.replace(password, "********")
            prompt = SUDO_PROMPT in buffer or (mode == "su" and SU_PROMPT.search(buffer))
            if prompt:
                buffer = ""
                answered += 1
                if answered > 3:
                    log.write("\nERREUR : mot de passe refusé.\n")
                    os.kill(pid, 9)
                    break
                os.write(fd, (password + "\n").encode())
                chunk = chunk.replace(SUDO_PROMPT, "")
                chunk = SU_PROMPT.sub("", chunk)
            log.write(chunk.replace("\r\n", "\n").replace("\r", "\n"))
        _, status = os.waitpid(pid, 0)
        code = os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else status >> 8
        log.write("\n__EXIT__ %s\n" % code)


if __name__ == "__main__":
    main()
