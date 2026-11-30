#!/usr/bin/env python3
"""prichal — тонкий CLI к API Причала для CI и терминала.

Один файл без зависимостей (только стандартная библиотека Python 3.9+).
Установка без sudo:

    mkdir -p ~/.local/bin && curl -fsSL https://prichal.tech/cli/prichal.py -o ~/.local/bin/prichal && chmod +x ~/.local/bin/prichal

Авторизация — API-токен из панели
(«Настройки → Интеграции → API-токены»): переменная PRICHAL_TOKEN или
`prichal login`, который сохраняет токен в ~/.config/prichal/config.json (0600).

    prichal login
    prichal projects
    prichal services shop
    prichal deploy shop [api]          # весь проект или один сервис
    prichal deploy shop api --wait     # дождаться исхода (для CI)
    prichal logs shop api [--tail 200]
    prichal env pull shop api > .env
    prichal env set shop api KEY=value OTHER=value
    prichal rollback shop api [--to 3]

Проект и сервис можно указать именем или числовым id. Адрес API —
PRICHAL_API (по умолчанию https://prichal.tech/api).

Раз в сутки CLI сверяет свою версию с опубликованной и, если вышла новая,
пишет об этом в stderr. В CI (переменная CI) и при PRICHAL_NO_UPDATE_CHECK=1
проверки нет.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import stat
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

__version__ = "1.1.0"

DEFAULT_API = "https://prichal.tech/api"
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "prichal" / "config.json"
UPDATE_EVERY = 24 * 3600
# Исходы деплоя для `deploy --wait` (статусы models/deployment.py).
DEPLOY_OK = {"running", "skipped"}
DEPLOY_FAILED = {"failed", "build_timeout", "cancelled"}
DEPLOY_STUCK = {
    "awaiting_approval": "миграции ждут подтверждения в панели",
    "pending_capacity": "приложение ждёт свободного места в кластере и запустится само",
}


class CliError(Exception):
    """Ошибка для человека: печатается без трассировки, код выхода 1."""


# ── конфигурация ─────────────────────────────────────────────────────────────


def load_config() -> dict:
    try:
        return json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg))
    CONFIG.chmod(stat.S_IRUSR | stat.S_IWUSR)


def api_base(cfg: dict) -> str:
    return (os.environ.get("PRICHAL_API") or cfg.get("api") or DEFAULT_API).rstrip("/")


def credentials() -> tuple[str, str]:
    cfg = load_config()
    token = os.environ.get("PRICHAL_TOKEN") or cfg.get("token")
    api = api_base(cfg)
    if not token:
        raise CliError("Нет токена: задайте PRICHAL_TOKEN или выполните `prichal login`.")
    return api, token


# ── HTTP ─────────────────────────────────────────────────────────────────────


def request(method: str, path: str, body: dict | None = None):
    api, token = credentials()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(api + path, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "User-Agent": f"prichal-cli/{__version__}",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read() or b"{}").get("detail")
        except ValueError:
            detail = None
        raise CliError(f"{e.code}: {detail or e.reason}") from None
    except urllib.error.URLError as e:
        raise CliError(f"API недоступен: {e.reason}") from None
    return json.loads(raw) if raw else None


def find_project(ref: str) -> dict:
    projects = request("GET", "/projects/")
    for p in projects:
        if str(p["id"]) == ref or p["name"] == ref:
            return p
    raise CliError(f"Проект «{ref}» не найден. Есть: {', '.join(p['name'] for p in projects) or '—'}")


def find_service(project: dict, ref: str) -> dict:
    services = request("GET", f"/projects/{project['id']}/services/")
    for s in services:
        if str(s["id"]) == ref or s["name"] == ref:
            return s
    raise CliError(f"Сервис «{ref}» не найден в {project['name']}. Есть: {', '.join(s['name'] for s in services)}")


# ── команды ──────────────────────────────────────────────────────────────────


def cmd_login(args, out) -> None:
    token = (args.token or getpass.getpass("API-токен (pat_…): ")).strip()
    if not token.startswith("pat_"):
        raise CliError("Это не API-токен: он начинается с pat_. Выпустите его в «Настройки → Интеграции».")
    cfg = load_config()
    cfg["token"] = token
    if args.api:
        cfg["api"] = args.api
    save_config(cfg)
    os.environ.setdefault("PRICHAL_TOKEN", token)
    me = request("GET", "/auth/me")
    print(f"Готово: {me.get('email') or me.get('username')}. Токен сохранён в {CONFIG}", file=out)


def cmd_projects(args, out) -> None:
    for p in request("GET", "/projects/"):
        print(f"{p['id']:>6}  {p['name']:<30} {p.get('last_deploy_status') or '—'}", file=out)


def cmd_services(args, out) -> None:
    project = find_project(args.project)
    for s in request("GET", f"/projects/{project['id']}/services/"):
        print(f"{s['id']:>6}  {s['name']:<24} {s.get('size') or ''}  {s.get('url') or ''}", file=out)


def cmd_deploy(args, out) -> None:
    project = find_project(args.project)
    if args.service:
        svc = find_service(project, args.service)
        result = request("POST", f"/projects/{project['id']}/services/{svc['id']}/deploy")
    else:
        result = request("POST", f"/projects/{project['id']}/deploy")
    if (result or {}).get("status") == "awaiting_payment":
        raise CliError(f"Деплой ждёт оплаты: {result.get('reason')}")
    ids = [i for i in (result or {}).get("deployment_ids") or [(result or {}).get("deployment_id")] if i]
    print(f"Деплой запущен: {', '.join(str(i) for i in ids)}", file=out)
    if args.wait:
        wait_deployments(ids, args.timeout, out)


def wait_deployments(ids: list, timeout: int, out) -> None:
    """Ждёт исхода каждого деплоя: без этого шаг CI зелёный, даже если сборка упала."""
    deadline = time.monotonic() + timeout
    pending = {i: "" for i in ids}
    while pending:
        for dep_id in list(pending):
            dep = request("GET", f"/deployments/{dep_id}")
            status = dep.get("status") or ""
            name = dep.get("service_name") or dep_id
            if status != pending[dep_id]:
                print(f"{name}: {status}", file=out)
                pending[dep_id] = status
            if status in DEPLOY_OK:
                del pending[dep_id]
            elif status in DEPLOY_FAILED:
                raise CliError(f"Деплой {dep_id} ({name}) не удался: {status}. Лог — в панели или `prichal logs`.")
            elif status in DEPLOY_STUCK:
                raise CliError(f"Деплой {dep_id} ({name}) остановился: {DEPLOY_STUCK[status]}.")
        if not pending:
            break
        if time.monotonic() >= deadline:
            raise CliError(f"Не дождались исхода за {timeout} с: {', '.join(f'{i} — {s}' for i, s in pending.items())}")
        time.sleep(5)
    print("Деплой завершён.", file=out)


def cmd_logs(args, out) -> None:
    project = find_project(args.project)
    svc = find_service(project, args.service)
    result = request("GET", f"/projects/{project['id']}/services/{svc['id']}/logs?tail={args.tail}")
    if result.get("error"):
        print(result["error"], file=sys.stderr)
    out.write(result.get("logs") or "")
    if result.get("logs") and not result["logs"].endswith("\n"):
        out.write("\n")


def _dotenv_value(value: str) -> str:
    if value == "" or any(c in value for c in " #\"'\n\\$"):
        return json.dumps(value, ensure_ascii=False)
    return value


def cmd_env_pull(args, out) -> None:
    project = find_project(args.project)
    svc = find_service(project, args.service)
    env = request("GET", f"/projects/{project['id']}/services/{svc['id']}/env")["env_vars"]
    for key in sorted(env):
        print(f"{key}={_dotenv_value(env[key])}", file=out)


def cmd_env_set(args, out) -> None:
    pairs = {}
    for item in args.pairs:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise CliError(f"Ожидалось KEY=value, получено «{item}»")
        pairs[key] = value
    project = find_project(args.project)
    svc = find_service(project, args.service)
    base = f"/projects/{project['id']}/services/{svc['id']}/env"
    # Ручка — ЗАМЕНА набора, поэтому сначала берём текущий и дописываем.
    env = {**request("GET", base)["env_vars"], **pairs}
    result = request("PUT", base, {"env_vars": env})
    print(f"Сохранено переменных: {result['count']}.", file=out)
    if result.get("requires_redeploy"):
        print("Приложение увидит их после перезапуска: prichal deploy или «Применить» в панели.", file=out)
    for ref in result.get("unresolved_refs") or []:
        print(f"Внимание: ссылке нечего подставить — {ref}", file=out)


def cmd_rollback(args, out) -> None:
    project = find_project(args.project)
    svc = find_service(project, args.service)
    body = {"release_number": args.to, "confirm_name": args.confirm}
    request("POST", f"/projects/{project['id']}/services/{svc['id']}/rollback", body)
    print(f"Откат {svc['name']} запущен" + (f" на v{args.to}" if args.to else "") + ".", file=out)


# ── проверка новой версии ────────────────────────────────────────────────────


def _version_tuple(v: str) -> tuple:
    return tuple(int(x) for x in v.strip().split("."))


def check_for_update(err) -> None:
    """Раз в сутки: опубликована ли версия новее. Любой сбой — молча мимо."""
    if os.environ.get("CI") or os.environ.get("PRICHAL_NO_UPDATE_CHECK"):
        return
    state = CONFIG.parent / "update-check.json"
    try:
        cached = json.loads(state.read_text())
    except (OSError, ValueError):
        cached = {}
    latest = cached.get("latest")
    site = api_base(load_config()).removesuffix("/api")
    if time.time() - float(cached.get("checked_at") or 0) >= UPDATE_EVERY:
        try:
            req = urllib.request.Request(site + "/cli/version.txt", headers={"User-Agent": f"prichal-cli/{__version__}"})
            with urllib.request.urlopen(req, timeout=2) as resp:
                latest = resp.read(64).decode().strip()
            _version_tuple(latest)
        except Exception:  # проверка версии не должна ронять команду
            return
        try:
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(json.dumps({"checked_at": time.time(), "latest": latest}))
        except OSError:
            pass
    try:
        newer = latest and _version_tuple(latest) > _version_tuple(__version__)
    except ValueError:
        return
    if newer:
        print(
            f"prichal: вышла версия {latest} (у вас {__version__}). Обновить:\n"
            f"  curl -fsSL {site}/cli/prichal.py -o {Path(sys.argv[0]).resolve()}",
            file=err,
        )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="prichal", description="CLI Причала")
    p.add_argument("--version", action="version", version=f"prichal {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("login", help="сохранить API-токен")
    s.add_argument("--token")
    s.add_argument("--api")
    s.set_defaults(fn=cmd_login)
    sub.add_parser("projects", help="список проектов").set_defaults(fn=cmd_projects)
    s = sub.add_parser("services", help="сервисы проекта")
    s.add_argument("project")
    s.set_defaults(fn=cmd_services)
    s = sub.add_parser("deploy", help="собрать и выкатить")
    s.add_argument("project")
    s.add_argument("service", nargs="?")
    s.add_argument("--wait", action="store_true", help="ждать исхода; код выхода 1, если деплой не удался")
    s.add_argument("--timeout", type=int, default=1800, help="сколько ждать с --wait, секунд")
    s.set_defaults(fn=cmd_deploy)
    s = sub.add_parser("logs", help="логи работающего приложения")
    s.add_argument("project")
    s.add_argument("service")
    s.add_argument("--tail", type=int, default=200)
    s.set_defaults(fn=cmd_logs)
    env = sub.add_parser("env", help="переменные сервиса").add_subparsers(dest="env_cmd", required=True)
    s = env.add_parser("pull", help="вывести в формате .env")
    s.add_argument("project")
    s.add_argument("service")
    s.set_defaults(fn=cmd_env_pull)
    s = env.add_parser("set", help="добавить или изменить KEY=value")
    s.add_argument("project")
    s.add_argument("service")
    s.add_argument("pairs", nargs="+")
    s.set_defaults(fn=cmd_env_set)
    s = sub.add_parser("rollback", help="откатить на прошлый здоровый релиз")
    s.add_argument("project")
    s.add_argument("service")
    s.add_argument("--to", type=int, help="номер релиза")
    s.add_argument("--confirm", help="имя сервиса — для отката через миграции")
    s.set_defaults(fn=cmd_rollback)
    return p


def main(argv: list[str] | None = None, out=sys.stdout) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.fn(args, out)
    except CliError as e:
        print(f"prichal: {e}", file=sys.stderr)
        return 1
    finally:
        # Только в живом терминале: в stdout не пишем никогда (`env pull > .env`).
        if sys.stderr.isatty():
            check_for_update(sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
