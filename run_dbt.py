import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent
DBT_DIR = ROOT_DIR / "dbt"


def _resolve_dbt_binary() -> str:
    scripts_dir = Path(sys.executable).resolve().parent
    for name in ("dbt.exe", "dbt"):
        candidate = scripts_dir / name
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("dbt")
    if found:
        return found
    raise RuntimeError("Исполняемый файл dbt не найден. Установи зависимости: pip install -r requirements-dbt.txt")


def _build_dbt_env() -> dict[str, str]:
    load_dotenv(ROOT_DIR / ".env")
    env = os.environ.copy()

    raw_url = env.get("MARKET_DATABASE_URL", "").strip()
    if raw_url and not env.get("DBT_PG_HOST"):
        parts = urlsplit(raw_url)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        if not parts.hostname or not parts.username or not parts.path.strip("/"):
            raise RuntimeError("Некорректный формат MARKET_DATABASE_URL.")

        env["DBT_PG_HOST"] = parts.hostname
        env["DBT_PG_PORT"] = str(parts.port or 5432)
        env["DBT_PG_USER"] = unquote(parts.username)
        env["DBT_PG_PASSWORD"] = unquote(parts.password or "")
        env["DBT_PG_DBNAME"] = parts.path.lstrip("/")
        env["DBT_PG_SSLMODE"] = query.get("sslmode", "require")

    env["DBT_PROFILES_DIR"] = str(DBT_DIR)
    return env


def main() -> None:
    if not DBT_DIR.is_dir():
        raise RuntimeError(f"Папка dbt проекта не найдена: {DBT_DIR}")

    args = sys.argv[1:] or ["debug"]
    dbt_bin = _resolve_dbt_binary()
    env = _build_dbt_env()

    res = subprocess.run([dbt_bin, *args], cwd=str(DBT_DIR), env=env, check=False)
    sys.exit(res.returncode)


if __name__ == "__main__":
    main()