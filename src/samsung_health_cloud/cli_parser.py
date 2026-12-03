from __future__ import annotations

import argparse
import os
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import NoReturn

import platformdirs

from .credentials import default_master_state_path
from .serialization import error_envelope, format_output

try:
    __version__ = version("samsung-re-health")
except PackageNotFoundError:
    try:
        __version__ = version("samsung-health-cloud")
    except PackageNotFoundError:
        __version__ = "0.7.2"

DEFAULT_MASTER_STATE = default_master_state_path()
DEFAULT_HEALTH_STATE = Path(platformdirs.user_state_dir("samsung-health-cloud")) / "state.json"
DEFAULT_EXPORT_ROOT = Path.home() / "samsung-health-exports"
DEFAULT_CACHE = Path(platformdirs.user_data_dir("samsung-health-cloud")) / "health.sqlite3"


class CliArgs(argparse.Namespace):
    """Argument types; command-specific attributes exist only for their subcommand."""

    command: str
    master_state: Path
    state: Path
    cache: Path
    timezone: str
    output: str | Path | None
    device_model: str
    device_alias: str
    country_code: str
    android_sdk: str
    android_release: str
    platform_version: str
    device_type: str
    country: str
    locale: str
    manifests_command: str
    manifest_id: str
    filter: str
    all: bool
    all_types: bool
    force: bool
    page_size: int
    limit: int
    offset: int
    e2ee_state: str
    since: str | None
    until: str | None
    page_token: str | None
    schema_revision: int
    output_dir: Path
    stop_on_error: bool
    max_download_mib: int | None
    sync_run_id: str
    query: str | None
    envelope: bool
    period: str | None
    latest: bool
    all_history: bool
    compare: str | None


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        err = error_envelope("invalid_arguments", message)
        sys.stdout.write(format_output(err, output_format="json") + "\n")
        sys.exit(2)


def _add_global_arguments(parser: JsonArgumentParser) -> None:
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--master-state",
        type=Path,
        default=Path(os.environ["SAMSUNG_ACCOUNT_MASTER_STATE"])
        if "SAMSUNG_ACCOUNT_MASTER_STATE" in os.environ
        else DEFAULT_MASTER_STATE,
        help="Path to Samsung Account master credentials",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=Path(os.environ["SAMSUNG_HEALTH_STATE"])
        if "SAMSUNG_HEALTH_STATE" in os.environ
        else DEFAULT_HEALTH_STATE,
        help="Path to Health session state",
    )
    parser.add_argument(
        "--cache",
        "--cache-db",
        dest="cache",
        type=Path,
        default=Path(
            os.environ.get("SAMSUNG_HEALTH_CACHE", os.environ.get("SAMSUNG_HEALTH_CACHE_DB", ""))
        )
        if ("SAMSUNG_HEALTH_CACHE" in os.environ or "SAMSUNG_HEALTH_CACHE_DB" in os.environ)
        else DEFAULT_CACHE,
        help="Path to SQLite mirror database",
    )
    parser.add_argument(
        "--timezone",
        default=os.environ.get("SAMSUNG_HEALTH_TIMEZONE", "UTC"),
        help="Timezone for dates and bounds (default: UTC)",
    )
    parser.add_argument(
        "--output",
        choices=("json", "jsonl", "pretty"),
        default="json",
        help="Output format (default: json)",
    )
    parser.add_argument(
        "--device-model",
        default=os.environ.get("SAMSUNG_HEALTH_DEVICE_MODEL", "SM-GENERIC"),
        help="Device model name for SCSP registration (default: SM-GENERIC)",
    )
    parser.add_argument(
        "--device-alias",
        default=os.environ.get("SAMSUNG_HEALTH_DEVICE_ALIAS", "Samsung Health Cloud Client"),
        help="Device alias for SCSP registration",
    )
    parser.add_argument(
        "--country-code",
        default=os.environ.get("SAMSUNG_HEALTH_COUNTRY_CODE", "USA"),
        help="ISO 3166-1 alpha-3 country code (default: USA)",
    )
    parser.add_argument(
        "--android-sdk",
        default=os.environ.get("SAMSUNG_HEALTH_ANDROID_SDK", "34"),
        help="Target Android SDK version (default: 34)",
    )
    parser.add_argument(
        "--android-release",
        default=os.environ.get("SAMSUNG_HEALTH_ANDROID_RELEASE", "14"),
        help="Target Android release version (default: 14)",
    )
    parser.add_argument(
        "--platform-version",
        default=os.environ.get("SAMSUNG_HEALTH_PLATFORM_VERSION", "6.0.0"),
        help="Target platform version (default: 6.0.0)",
    )
    parser.add_argument(
        "--device-type",
        default=os.environ.get("SAMSUNG_HEALTH_DEVICE_TYPE", "phone"),
        help="Device type (default: phone)",
    )


def _add_account_commands(subparsers: argparse._SubParsersAction[JsonArgumentParser]) -> None:
    subparsers.add_parser("init", help="Initialiser ou renouveler la session Health/SCSP")
    subparsers.add_parser("status", help="Afficher la présence et les échéances des jetons")
    subparsers.add_parser("doctor", help="Vérifier les prérequis locaux sans afficher de secret")
    subparsers.add_parser(
        "install-handler", help="Installer le gestionnaire privé du callback Samsung Account"
    )
    auth_start = subparsers.add_parser(
        "auth-start",
        help="Générer l’URL de connexion Samsung Account",  # noqa: RUF001 - Preserve French typography in CLI help.
    )
    auth_start.add_argument("--country", default="us")
    auth_start.add_argument("--locale", default="en-US")
    subparsers.add_parser(
        "auth-complete", help="Consommer le callback capturé et créer le master state"
    )
    subparsers.add_parser(
        "account-status", help="Afficher le statut non secret du master Samsung Account"
    )

    manifests = subparsers.add_parser(
        "manifests", help="Consulter le catalogue local des types Samsung Health"
    )
    manifest_commands = manifests.add_subparsers(dest="manifests_command", required=True)
    list_parser = manifest_commands.add_parser("list", help="Lister tous les types connus")
    list_parser.add_argument("--filter", default="")
    show_parser = manifest_commands.add_parser("show", help="Afficher les métadonnées d’un type")  # noqa: RUF001 - Preserve French typography in CLI help.
    show_parser.add_argument("manifest_id")
    export_parser = manifest_commands.add_parser(
        "export", help="Export the active catalog for candidate preparation"
    )
    export_parser.add_argument("output", type=Path)


def _add_record_commands(subparsers: argparse._SubParsersAction[JsonArgumentParser]) -> None:
    read_parser = subparsers.add_parser("read", help="Lire et afficher les documents d’un type")  # noqa: RUF001 - Preserve French typography in CLI help.
    read_parser.add_argument("manifest_id")
    read_limit = read_parser.add_mutually_exclusive_group()
    read_limit.add_argument("--limit", type=int, default=20)
    read_limit.add_argument("--all", action="store_true")
    read_parser.add_argument("--page-size", type=int, default=200)
    read_parser.add_argument("--format", choices=("json", "jsonl", "pretty"), default="json")
    read_parser.add_argument(
        "--e2ee-state", choices=("disabled", "enabled", "none"), default="disabled"
    )
    read_parser.add_argument("--since", help="Début ISO-8601")
    read_parser.add_argument("--until", help="Fin ISO-8601")

    export_parser = subparsers.add_parser(
        "export", help="Exporter intégralement un type en JSONL reprenable"
    )
    export_parser.add_argument("manifest_id")
    export_parser.add_argument("--output", type=Path)
    export_parser.add_argument("--page-size", type=int, default=50)
    export_parser.add_argument(
        "--e2ee-state", choices=("disabled", "enabled", "none"), default="disabled"
    )
    export_parser.add_argument("--since")
    export_parser.add_argument("--until")

    export_all = subparsers.add_parser(
        "export-all", help="Exporter séquentiellement tous les types du catalogue"
    )
    export_all.add_argument("--output-dir", type=Path, default=DEFAULT_EXPORT_ROOT)
    export_all.add_argument("--page-size", type=int, default=50)
    export_all.add_argument(
        "--e2ee-state", choices=("disabled", "enabled", "none"), default="disabled"
    )
    export_all.add_argument("--stop-on-error", action="store_true")
    export_all.add_argument("--since")
    export_all.add_argument("--until")

    documents = subparsers.add_parser(
        "documents", help="Compatibilité : lire une page avec une révision explicite"
    )
    documents.add_argument("manifest_id")
    documents.add_argument("--schema-revision", required=True, type=int)
    documents.add_argument("--limit", type=int, default=1)
    documents.add_argument("--page-token")


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(
        prog="samsung-re-health",
        description="Unofficial reverse-engineered Samsung Health Cloud SDK, JSON CLI and MCP server for private-protocol sync and local analysis",
    )
    _add_global_arguments(parser)

    subparsers = parser.add_subparsers(
        dest="command", required=True, parser_class=JsonArgumentParser
    )

    _add_account_commands(subparsers)
    _add_record_commands(subparsers)
    for name, help_text in (
        ("summary", "Résumé santé consolidé d’une journée"),  # noqa: RUF001 - Preserve French typography in CLI help.
        ("steps", "Pas consolidés d’une journée"),  # noqa: RUF001 - Preserve French typography in CLI help.
        ("sleep", "Sommeil consolidé de la nuit se terminant ce jour"),
        ("heart-rate", "Statistiques cardiaques consolidées d’une journée"),  # noqa: RUF001 - Preserve French typography in CLI help.
    ):
        report = subparsers.add_parser(name, help=help_text)
        report.add_argument("day", nargs="?", help="Date YYYY-MM-DD (aujourd’hui par défaut)")  # noqa: RUF001 - Preserve French typography in CLI help.
        report.add_argument(
            "--no-sync",
            action="store_true",
            help="Lire immédiatement le cache sans réseau",
        )

    weight = subparsers.add_parser("weight", help="Dernière mesure de poids consolidée")
    weight.add_argument(
        "--no-sync", action="store_true", help="Lire immédiatement le cache sans réseau"
    )

    sync = subparsers.add_parser("sync", help="Actualiser le cache local en arrière-plan")
    sync.add_argument("--all-types", action="store_true", help="Importer les types du catalogue")
    sync.add_argument("--force", action="store_true", help="Ignorer la fraîcheur du cache")
    sync.add_argument("--max-download-mib", type=int, help="Limite des réponses HTTP (Mio)")

    subparsers.add_parser("sync-status", help="État du service de synchronisation")

    subparsers.add_parser("cache-status", help="État synthétique du cache local")

    types_parser = subparsers.add_parser(
        "types", help="Rechercher tous les types de données disponibles"
    )
    types_parser.add_argument("filter", nargs="?", default="")

    data_parser = subparsers.add_parser(
        "data",
        help="Lire n’importe quel type depuis le miroir universel",  # noqa: RUF001 - Preserve French typography in CLI help.
    )
    data_parser.add_argument("query", help="Nom humain, suffixe ou identifiant complet du type")
    data_parser.add_argument("--since", help="Début ISO-8601")
    data_parser.add_argument("--until", help="Fin ISO-8601")
    data_parser.add_argument("--limit", type=int, default=100)
    data_parser.add_argument("--offset", type=int, default=0)
    data_parser.add_argument(
        "--envelope",
        action="store_true",
        help="Inclure fichiers, URLs et métadonnées cloud",
    )
    data_parser.add_argument(
        "--no-sync", action="store_true", help="Lire uniquement le cache local"
    )

    inventory_parser = subparsers.add_parser(
        "inventory", help="Couverture, champs et contenus annexes du miroir"
    )
    inventory_parser.add_argument("query", nargs="?", help="Type précis ; tous les types si absent")

    schema_parser = subparsers.add_parser(
        "schema", help="Sémantique sourcée et couverture de tous les champs observés"
    )
    schema_parser.add_argument(
        "query", nargs="?", help="Type précis ; audit global synthétique si absent"
    )

    analyze = subparsers.add_parser(
        "analyze",
        help="Vue analytique pertinente d’un type, événement ou intervalle",  # noqa: RUF001 - Preserve French typography in CLI help.
    )
    analyze.add_argument(
        "query",
        help="sleep, activity, exercise ou n’importe quel type du catalogue",  # noqa: RUF001 - Preserve French typography in CLI help.
    )
    analyze.add_argument(
        "--latest", action="store_true", help="Analyser le dernier événement pertinent"
    )
    analyze.add_argument("--period", choices=("day", "week", "month"), help="Période civile")
    analyze.add_argument("--since", help="Début ISO-8601 explicite")
    analyze.add_argument("--until", help="Fin ISO-8601 explicite")
    analyze.add_argument(
        "--compare",
        choices=("previous",),
        help="Comparer à la période précédente équivalente",
    )
    analyze.add_argument(
        "--all-history",
        action="store_true",
        help="Analyser tout l’historique disponible",  # noqa: RUF001 - Preserve French typography in CLI help.
    )
    analyze.add_argument(
        "--no-sync",
        action="store_true",
        help="Analyser immédiatement le miroir sans réseau",
    )

    return parser
