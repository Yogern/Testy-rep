"""Interactive Wispbyte Console & CLI command processor.

Runs live inside the Wispbyte (Pterodactyl) stdin console while Uvicorn is serving,
AND can also be invoked as a standalone CLI via `python cli.py <command>`.
Superadmin accounts can ONLY be created via this console (never through the Web UI).
"""

from __future__ import annotations

import shlex
import sys
import threading
import time
from typing import Any

from .config import ALL_PERMISSIONS
from .database import Database
from .security import (
    check_service_switch,
    generate_api_key,
    hash_password,
    parse_duration_seconds,
)

HELP_TEXT = """
╔══════════════════════════════════════════════════════════════════════════╗
║                    VoxGlass Wispbyte Console Commands                    ║
╠══════════════════════════════════════════════════════════════════════════╣
║  СУПЕРАДМИН (создаётся ТОЛЬКО в консоли Wispbyte!):                      ║
║    superadmin create <login> <password>                                  ║
║    superadmin passwd <login> <new_password>                              ║
║    superadmin reset-2fa <login>                                          ║
║                                                                          ║
║  АДМИНИСТРАТОРЫ И ПРАВА (RBAC):                                          ║
║    admin create <login> <password> [perm1,perm2|all]                     ║
║    admin perms <login> <perm1,perm2|all|none>                            ║
║    admin passwd <login> <new_password>                                   ║
║    admin toggle <login> <on|off>                                         ║
║    admin delete <login>                                                  ║
║    admin list                                                            ║
║                                                                          ║
║  УПРАВЛЕНИЕ ВЕБ-ИНТЕРФЕЙСОМ И API (в т.ч. по таймеру!):                  ║
║    web enable [длительность: 30s | 5m | 2h]                              ║
║    web disable                                                           ║
║    api enable [длительность: 30s | 5m | 2h]                              ║
║    api disable                                                           ║
║    access <public|auth>        (доступ к веб-TTS: всем или по логину)    ║
║                                                                          ║
║  API КЛЮЧИ И КАСТОМНЫЕ ССЫЛКИ:                                           ║
║    key create <name> [password=-] [rpm=60]                               ║
║    key list | key delete <id>                                            ║
║    route create <path> [auth=none|password|key|key_password] [pass=-]    ║
║    route list | route delete <id>                                        ║
║                                                                          ║
║  TTS ДВИЖКИ (выборочная установка для экономии диска!):                  ║
║    engine list                                                           ║
║    engine install <edge|piper|silero|sherpa>                             ║
║    engine uninstall <edge|piper|silero|sherpa>                           ║
║    engine download <engine> <model_id>                                   ║
║                                                                          ║
║  БЕЗОПАСНОСТЬ И МОНИТОРИНГ:                                              ║
║    status                      (статус сервера, таймеры, диски, RAM)     ║
║    ban <ip> [reason]           | unban <ip> | bans                       ║
║    setting set <key> <value>   | setting list                            ║
║    audit [limit=15]            | help                                    ║
╚══════════════════════════════════════════════════════════════════════════╝
""".strip()


class ConsoleProcessor:
    """Executes console commands against Database and TTSManager."""

    def __init__(self, db: Database, tts_manager: Any = None) -> None:
        self.db = db
        self.tts_manager = tts_manager

    def execute(self, raw_line: str) -> str:
        line = raw_line.strip()
        if not line:
            return ""
        try:
            parts = shlex.split(line)
        except ValueError as exc:
            return f"[ERROR] Синтаксическая ошибка команды: {exc}"
        if not parts:
            return ""

        cmd = parts[0].lower()
        args = parts[1:]

        try:
            if cmd in ("help", "?", "h"):
                return HELP_TEXT
            if cmd == "status":
                return self._cmd_status()
            if cmd == "superadmin":
                return self._cmd_superadmin(args)
            if cmd == "admin":
                return self._cmd_admin(args)
            if cmd in ("web", "api"):
                return self._cmd_service_toggle(cmd, args)
            if cmd == "access":
                return self._cmd_access(args)
            if cmd == "key":
                return self._cmd_key(args)
            if cmd == "route":
                return self._cmd_route(args)
            if cmd == "engine":
                return self._cmd_engine(args)
            if cmd == "ban":
                return self._cmd_ban(args)
            if cmd == "unban":
                return self._cmd_unban(args)
            if cmd == "bans":
                return self._cmd_bans()
            if cmd == "setting":
                return self._cmd_setting(args)
            if cmd == "audit":
                return self._cmd_audit(args)
            return f"[ERROR] Неизвестная команда '{cmd}'. Введите 'help' для списка команд."
        except Exception as exc:
            return f"[ERROR] {exc}"

    def _cmd_status(self) -> str:
        web_on, web_rem = check_service_switch(self.db, "web")
        api_on, api_rem = check_service_switch(self.db, "api")
        access = self.db.get_setting("web_access_mode", "auth_required")
        users = self.db.list_users()
        supers = sum(1 for u in users if u["role"] == "superadmin")
        admins = sum(1 for u in users if u["role"] == "admin")
        keys = len(self.db.list_api_keys())
        routes = len(self.db.list_custom_routes())
        web_s = f"ON (таймер: {int(web_rem)}с)" if (web_on and web_rem) else ("ON" if web_on else "OFF")
        api_s = f"ON (таймер: {int(api_rem)}с)" if (api_on and api_rem) else ("ON" if api_on else "OFF")
        lines = [
            "=== VoxGlass Status ===",
            f"Web UI     : {web_s} | Режим доступа: {access}",
            f"API        : {api_s} | Префикс: {self.db.get_setting('api_prefix', '/api/v1')}",
            f"Аккаунты   : суперадминов={supers}, админов={admins}",
            f"Ключи/Ссылки: API ключей={keys}, кастомных маршрутов={routes}",
        ]
        if self.tts_manager is not None:
            st = self.tts_manager.get_engines_status()
            eng_summary = ", ".join(
                f"{e['id']}={'OK' if e['installed'] else 'нет'}" for e in st
            )
            lines.append(f"TTS движки : {eng_summary}")
        return "\n".join(lines)

    def _cmd_superadmin(self, args: list[str]) -> str:
        if len(args) < 2:
            return "Использование: superadmin create <login> <password> | passwd <login> <new_pass> | reset-2fa <login>"
        sub = args[0].lower()
        if sub == "create":
            if len(args) < 3:
                return "Использование: superadmin create <login> <password>"
            login, pwd = args[1], args[2]
            if len(pwd) < 8:
                return "[ERROR] Пароль суперадмина должен быть не короче 8 символов."
            if self.db.get_user_by_username(login):
                return f"[ERROR] Пользователь '{login}' уже существует."
            self.db.create_user(login, hash_password(pwd), "superadmin", list(ALL_PERMISSIONS), created_by="console")
            self.db.log_audit("console", "superadmin.create", target=login)
            return f"[OK] Суперадминистратор '{login}' успешно создан."
        if sub == "passwd":
            if len(args) < 3:
                return "Использование: superadmin passwd <login> <new_password>"
            login, pwd = args[1], args[2]
            if len(pwd) < 8:
                return "[ERROR] Пароль должен быть не короче 8 символов."
            u = self.db.get_user_by_username(login)
            if not u:
                return f"[ERROR] Пользователь '{login}' не найден."
            self.db.update_user(u["id"], password_hash=hash_password(pwd), failed_attempts=0, locked_until=0)
            self.db.delete_user_sessions(u["id"])
            self.db.log_audit("console", "superadmin.passwd", target=login)
            return f"[OK] Пароль для '{login}' обновлён, активные сессии сброшены."
        if sub == "reset-2fa":
            login = args[1]
            u = self.db.get_user_by_username(login)
            if not u:
                return f"[ERROR] Пользователь '{login}' не найден."
            self.db.update_user(u["id"], totp_secret=None, totp_enabled=False, recovery_codes=[])
            self.db.log_audit("console", "superadmin.reset_2fa", target=login)
            return f"[OK] 2FA сброшена для '{login}'."
        return "[ERROR] Неизвестная подкоманда superadmin."

    def _cmd_admin(self, args: list[str]) -> str:
        if not args:
            return "Использование: admin create|perms|passwd|toggle|delete|list ..."
        sub = args[0].lower()
        if sub == "list":
            users = self.db.list_users()
            if not users:
                return "Пользователей нет. Создайте суперадмина: superadmin create <login> <password>"
            rows = ["ID | Логин | Роль | Активен | 2FA | Права"]
            for u in users:
                perms = "ALL" if u["role"] == "superadmin" else ",".join(u["permissions"]) or "-"
                rows.append(
                    f"{u['id']} | {u['username']} | {u['role']} | {'да' if u['is_active'] else 'нет'} | "
                    f"{'ON' if u['totp_enabled'] else 'OFF'} | {perms}"
                )
            return "\n".join(rows)
        if sub == "create":
            if len(args) < 3:
                return "Использование: admin create <login> <password> [perm1,perm2|all]"
            login, pwd = args[1], args[2]
            if len(pwd) < 8:
                return "[ERROR] Пароль должен быть не короче 8 символов."
            if self.db.get_user_by_username(login):
                return f"[ERROR] Пользователь '{login}' уже существует."
            raw_perms = args[3] if len(args) > 3 else "tts.use"
            perms = list(ALL_PERMISSIONS) if raw_perms.lower() == "all" else [
                p.strip() for p in raw_perms.split(",") if p.strip() in ALL_PERMISSIONS
            ]
            self.db.create_user(login, hash_password(pwd), "admin", perms, created_by="console")
            self.db.log_audit("console", "admin.create", target=login, details={"permissions": perms})
            return f"[OK] Админ '{login}' создан с правами: {', '.join(perms) or 'нет'}."
        if sub == "perms":
            if len(args) < 3:
                return f"Использование: admin perms <login> <perm1,perm2|all|none>\nДоступные: {', '.join(ALL_PERMISSIONS)}"
            u = self.db.get_user_by_username(args[1])
            if not u:
                return f"[ERROR] Пользователь '{args[1]}' не найден."
            raw = args[2].lower()
            if raw == "all":
                perms = list(ALL_PERMISSIONS)
            elif raw == "none":
                perms = []
            else:
                perms = [p.strip() for p in args[2].split(",") if p.strip() in ALL_PERMISSIONS]
            self.db.update_user(u["id"], permissions=perms)
            self.db.log_audit("console", "admin.perms", target=u["username"], details={"permissions": perms})
            return f"[OK] Права '{u['username']}' обновлены: {', '.join(perms) or 'нет'}."
        if sub == "passwd":
            if len(args) < 3:
                return "Использование: admin passwd <login> <new_password>"
            u = self.db.get_user_by_username(args[1])
            if not u:
                return f"[ERROR] Пользователь '{args[1]}' не найден."
            if len(args[2]) < 8:
                return "[ERROR] Пароль должен быть не короче 8 символов."
            self.db.update_user(u["id"], password_hash=hash_password(args[2]), failed_attempts=0, locked_until=0)
            self.db.delete_user_sessions(u["id"])
            self.db.log_audit("console", "admin.passwd", target=u["username"])
            return f"[OK] Пароль '{u['username']}' изменён."
        if sub == "toggle":
            if len(args) < 3:
                return "Использование: admin toggle <login> <on|off>"
            u = self.db.get_user_by_username(args[1])
            if not u:
                return f"[ERROR] Пользователь '{args[1]}' не найден."
            active = args[2].lower() in ("on", "true", "1", "enable")
            self.db.update_user(u["id"], is_active=active)
            if not active:
                self.db.delete_user_sessions(u["id"])
            self.db.log_audit("console", "admin.toggle", target=u["username"], details={"active": active})
            return f"[OK] Пользователь '{u['username']}' {'включён' if active else 'отключён'}."
        if sub == "delete":
            if len(args) < 2:
                return "Использование: admin delete <login>"
            u = self.db.get_user_by_username(args[1])
            if not u:
                return f"[ERROR] Пользователь '{args[1]}' не найден."
            self.db.delete_user(u["id"])
            self.db.log_audit("console", "admin.delete", target=u["username"])
            return f"[OK] Пользователь '{u['username']}' удалён."
        return "[ERROR] Неизвестная подкоманда admin."

    def _cmd_service_toggle(self, service: str, args: list[str]) -> str:
        if not args:
            on, rem = check_service_switch(self.db, service)
            extra = f" (выключится через {int(rem)}с)" if (on and rem) else ""
            return f"{service.upper()} сейчас: {'ВКЛЮЧЁН' if on else 'ВЫКЛЮЧЕН'}{extra}"
        action = args[0].lower()
        if action in ("enable", "on", "start"):
            if len(args) >= 2:
                secs = parse_duration_seconds(args[1])
                deadline = time.time() + secs
                self.db.set_settings_bulk({f"{service}_enabled": "true", f"{service}_disable_at": f"{deadline:.3f}"})
                self.db.log_audit("console", f"{service}.enable_timed", details={"seconds": secs})
                return f"[OK] {service.upper()} ВКЛЮЧЁН на {secs} сек. После истечения выключится автоматически."
            self.db.set_settings_bulk({f"{service}_enabled": "true", f"{service}_disable_at": ""})
            self.db.log_audit("console", f"{service}.enable")
            return f"[OK] {service.upper()} ВКЛЮЧЁН постоянно."
        if action in ("disable", "off", "stop"):
            self.db.set_settings_bulk({f"{service}_enabled": "false", f"{service}_disable_at": ""})
            self.db.log_audit("console", f"{service}.disable")
            return f"[OK] {service.upper()} ВЫКЛЮЧЕН. Из веб-интерфейса его нельзя включить обратно."
        return f"Использование: {service} enable [30s|5m|2h] | {service} disable"

    def _cmd_access(self, args: list[str]) -> str:
        if not args or args[0].lower() not in ("public", "auth", "auth_required"):
            cur = self.db.get_setting("web_access_mode", "auth_required")
            return f"Текущий режим доступа: {cur}. Использование: access <public|auth>"
        mode = "public" if args[0].lower() == "public" else "auth_required"
        self.db.set_setting("web_access_mode", mode)
        self.db.log_audit("console", "access.mode", details={"mode": mode})
        return f"[OK] Режим доступа к Web TTS установлен: {mode}"

    def _cmd_key(self, args: list[str]) -> str:
        if not args:
            return "Использование: key create <name> [password=-] [rpm=60] | key list | key delete <id>"
        sub = args[0].lower()
        if sub == "list":
            keys = self.db.list_api_keys()
            if not keys:
                return "API ключей нет."
            return "\n".join(
                f"#{k['id']} | {k['name']} | {k['key_prefix']} | pass={'да' if k['has_password'] else 'нет'} | "
                f"rpm={k['rate_limit_rpm']} | reqs={k['total_requests']} | {'ON' if k['is_active'] else 'OFF'}"
                for k in keys
            )
        if sub == "create":
            if len(args) < 2:
                return "Использование: key create <name> [password=-] [rpm=60]"
            name = args[1]
            pwd = args[2] if len(args) > 2 and args[2] != "-" else None
            rpm = int(args[3]) if len(args) > 3 else 60
            raw, prefix, khash = generate_api_key()
            rec = self.db.create_api_key(
                name=name,
                key_prefix=prefix,
                key_hash=khash,
                password_hash=hash_password(pwd) if pwd else None,
                rate_limit_rpm=rpm,
                created_by="console",
            )
            self.db.log_audit("console", "apikey.create", target=name)
            return f"[OK] Создан ключ #{rec['id']} '{name}':\n  KEY: {raw}\n  (Сохраните сейчас — повторно ключ не показывается!)"
        if sub == "delete" and len(args) >= 2:
            ok = self.db.delete_api_key(int(args[1]))
            return "[OK] Ключ удалён." if ok else "[ERROR] Ключ не найден."
        return "[ERROR] Неизвестная подкоманда key."

    def _cmd_route(self, args: list[str]) -> str:
        if not args:
            return "Использование: route create <path> [auth=none|password|key|key_password] [pass=-] | route list | route delete <id>"
        sub = args[0].lower()
        if sub == "list":
            routes = self.db.list_custom_routes()
            if not routes:
                return "Кастомных ссылок нет."
            return "\n".join(
                f"#{r['id']} | {r['path']} | auth={r['auth_mode']} | {r['default_engine']}:{r['default_voice']} | "
                f"hits={r['total_requests']} | {'ON' if r['enabled'] else 'OFF'}"
                for r in routes
            )
        if sub == "create" and len(args) >= 2:
            path = args[1]
            auth_mode = args[2] if len(args) > 2 else "none"
            pwd = args[3] if len(args) > 3 and args[3] != "-" else None
            rec = self.db.create_custom_route(
                {
                    "name": path,
                    "path": path,
                    "auth_mode": auth_mode,
                    "password_hash": hash_password(pwd) if pwd else None,
                    "created_by": "console",
                }
            )
            self.db.log_audit("console", "route.create", target=rec["path"])
            return f"[OK] Кастомный маршрут #{rec['id']} создан: {rec['path']} (auth={rec['auth_mode']})"
        if sub == "delete" and len(args) >= 2:
            ok = self.db.delete_custom_route(int(args[1]))
            return "[OK] Маршрут удалён." if ok else "[ERROR] Маршрут не найден."
        return "[ERROR] Неизвестная подкоманда route."

    def _cmd_engine(self, args: list[str]) -> str:
        if self.tts_manager is None:
            return "[ERROR] TTSManager не инициализирован."
        if not args or args[0].lower() == "list":
            st = self.tts_manager.get_engines_status()
            lines = ["ID | Название | Установлен | Модели | Диск (MB)"]
            for e in st:
                lines.append(
                    f"{e['id']} | {e['name']} | {'ДА' if e['installed'] else 'НЕТ'} | "
                    f"{e['installed_models_count']} | {e['disk_mb']:.1f} MB"
                )
            return "\n".join(lines)
        sub = args[0].lower()
        if sub == "install" and len(args) >= 2:
            res = self.tts_manager.install_engine_package(args[1].lower())
            self.db.log_audit("console", "engine.install", target=args[1].lower(), details=res)
            return f"[{'OK' if res.get('ok') else 'ERROR'}] {res.get('message', '')}"
        if sub == "uninstall" and len(args) >= 2:
            res = self.tts_manager.uninstall_engine(args[1].lower())
            self.db.log_audit("console", "engine.uninstall", target=args[1].lower(), details=res)
            return f"[{'OK' if res.get('ok') else 'ERROR'}] {res.get('message', '')}"
        if sub == "download" and len(args) >= 3:
            res = self.tts_manager.download_model(args[1].lower(), args[2])
            self.db.log_audit("console", "engine.download_model", target=f"{args[1]}:{args[2]}", details=res)
            return f"[{'OK' if res.get('ok') else 'ERROR'}] {res.get('message', '')}"
        return "Использование: engine list | install <id> | uninstall <id> | download <engine> <model_id>"

    def _cmd_ban(self, args: list[str]) -> str:
        if not args:
            return "Использование: ban <ip> [reason]"
        ip = args[0]
        reason = " ".join(args[1:]) if len(args) > 1 else "Забанен из консоли"
        self.db.ban_ip(ip, reason=reason, banned_by="console")
        self.db.log_audit("console", "ip.ban", target=ip, details={"reason": reason})
        return f"[OK] IP {ip} заблокирован."

    def _cmd_unban(self, args: list[str]) -> str:
        if not args:
            return "Использование: unban <ip>"
        ok = self.db.unban_ip(args[0])
        self.db.log_audit("console", "ip.unban", target=args[0])
        return f"[OK] IP {args[0]} разблокирован." if ok else f"[INFO] IP {args[0]} не был в бане."

    def _cmd_bans(self) -> str:
        bans = self.db.list_ip_bans()
        if not bans:
            return "Список заблокированных IP пуст."
        return "\n".join(f"{b['ip']} | {b['reason']} | by={b['banned_by']}" for b in bans)

    def _cmd_setting(self, args: list[str]) -> str:
        if not args or args[0].lower() == "list":
            s = self.db.get_all_settings()
            return "\n".join(f"{k} = {v}" for k, v in sorted(s.items()))
        if args[0].lower() == "set" and len(args) >= 3:
            self.db.set_setting(args[1], " ".join(args[2:]))
            self.db.log_audit("console", "setting.set", target=args[1])
            return f"[OK] Настройка {args[1]} обновлена."
        return "Использование: setting list | setting set <key> <value>"

    def _cmd_audit(self, args: list[str]) -> str:
        limit = int(args[0]) if args and args[0].isdigit() else 15
        logs = self.db.list_audit_logs(limit=limit)
        if not logs:
            return "Журнал аудита пуст."
        out = []
        for entry in logs:
            ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry["ts"]))
            out.append(f"[{ts_str}] {entry['actor']} -> {entry['action']} ({entry['target']}) [{entry['status']}]")
        return "\n".join(out)


def start_stdin_console_thread(processor: ConsoleProcessor) -> threading.Thread:
    """Start a daemon thread reading commands from Wispbyte's live stdin console."""

    def _loop() -> None:
        print("\n[VoxGlass Console] Готова к командам! Введите 'help' для справки.", flush=True)
        if processor.db.count_superadmins() == 0:
            print(
                "[VoxGlass Security] ВНИМАНИЕ: Суперадминистратор ещё не создан!\n"
                "  Выполните прямо здесь: superadmin create admin ВАШ_НАДЁЖНЫЙ_ПАРОЛЬ",
                flush=True,
            )
        while True:
            try:
                line = sys.stdin.readline()
                if not line:
                    time.sleep(0.5)
                    continue
                output = processor.execute(line)
                if output:
                    print(output, flush=True)
            except (EOFError, KeyboardInterrupt):
                break
            except Exception as exc:
                print(f"[VoxGlass Console Error] {exc}", flush=True)

    t = threading.Thread(target=_loop, name="voxglass-console", daemon=True)
    t.start()
    return t
