from flask import Flask, request, render_template, jsonify
from string import Formatter
import json
import os
import subprocess
import threading
import uuid

app = Flask(__name__)

DOWNLOAD_DIR = "/downloads"
CONFIG_DIR = "/config"
CONFIG_FILE = os.path.join(CONFIG_DIR, "spotiflac.json")

DEFAULT_TEMPLATE = "{album_artist}/{year} - {album}/{track}. {title}"
ALLOWED_TEMPLATE_FIELDS = {
    "album_artist",
    "artist",
    "year",
    "album",
    "track",
    "title",
}

tasks = {}

MESSAGES = {
    "tr": {
        "no_url": "Lütfen bir Spotify linki girin.",
        "processing": "İndirme arka planda devam ediyor...",
        "completed": "İndirme başarıyla tamamlandı!",
        "error": "Bir hata oluştu.",
        "not_found": "Görev bulunamadı.",
    },
    "en": {
        "no_url": "Please enter a Spotify link.",
        "processing": "Download is processing in the background...",
        "completed": "Download completed successfully!",
        "error": "An error occurred.",
        "not_found": "Task not found.",
    },
}


def validate_template(template):
    """Check template syntax and reject absolute or parent-traversal paths."""
    if not isinstance(template, str) or not template.strip():
        raise ValueError("Template cannot be empty.")

    if len(template) > 300:
        raise ValueError("Template must be 300 characters or fewer.")

    if template.startswith("/") or "\\" in template or "\x00" in template:
        raise ValueError("Use a relative path with forward slashes.")

    if any(part in {".", ".."} for part in template.split("/")):
        raise ValueError("Template cannot contain '.' or '..' path segments.")

    try:
        for _, field, format_spec, conversion in Formatter().parse(template):
            if field is None:
                continue

            if field not in ALLOWED_TEMPLATE_FIELDS:
                raise ValueError(f"Unsupported template field: {{{field}}}")

            if format_spec or conversion:
                raise ValueError(
                    "Format specifications and conversions are not supported."
                )
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Invalid template syntax.") from exc

    return template


def load_settings():
    """Load saved settings, falling back to the built-in default."""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as config_file:
            settings = json.load(config_file)

        template = settings.get("custom_template", DEFAULT_TEMPLATE)
        return {"custom_template": validate_template(template)}

    except FileNotFoundError:
        return {"custom_template": DEFAULT_TEMPLATE}
    except (json.JSONDecodeError, ValueError, TypeError):
        app.logger.exception(
            "Could not read valid settings from %s; using the default template.",
            CONFIG_FILE,
        )
        return {"custom_template": DEFAULT_TEMPLATE}


def save_settings(template):
    """Validate and atomically save settings to the mounted config directory."""
    template = validate_template(template)
    os.makedirs(CONFIG_DIR, exist_ok=True)

    temporary_file = CONFIG_FILE + ".tmp"
    with open(temporary_file, "w", encoding="utf-8") as config_file:
        json.dump({"custom_template": template}, config_file, indent=2)
        config_file.write("\n")

    os.replace(temporary_file, CONFIG_FILE)
    return template


def run_download(task_id, url, folder_structure, service, lang, custom_template):
    try:
        if folder_structure == "custom":
            filename_format = custom_template
        elif folder_structure == "artist_album":
            filename_format = "{artist}/{album}/{title}"
        elif folder_structure == "artist":
            filename_format = "{artist}/{title}"
        else:
            filename_format = "{artist} - {title}"

        py_script = """
import sys
from SpotiFLAC import SpotiFLAC

url = sys.argv[1]
output_dir = sys.argv[2]
service = sys.argv[3]
filename_format = sys.argv[4]

try:
    SpotiFLAC(
        url=url,
        output_dir=output_dir,
        services=[service],
        filename_format=filename_format,
        use_track_numbers=True,
    )
except Exception as exc:
    print(str(exc), file=sys.stderr)
    sys.exit(1)
"""

        process = subprocess.run(
            [
                "python3",
                "-c",
                py_script,
                url,
                DOWNLOAD_DIR,
                service,
                filename_format,
            ],
            capture_output=True,
            text=True,
        )

        if process.returncode == 0:
            tasks[task_id] = {
                "status": "completed",
                "message": MESSAGES[lang]["completed"],
                "log": process.stdout,
            }
        else:
            tasks[task_id] = {
                "status": "error",
                "message": MESSAGES[lang]["error"],
                "log": process.stderr or process.stdout,
            }

    except Exception as exc:
        tasks[task_id] = {
            "status": "error",
            "message": MESSAGES[lang]["error"],
            "log": str(exc),
        }


@app.route("/")
def index():
    return render_template(
        "index.html",
        custom_template=load_settings()["custom_template"],
    )


@app.route("/settings", methods=["POST"])
def update_settings():
    template = request.form.get("custom_template", "")

    try:
        saved_template = save_settings(template)
        return jsonify({
            "status": "ok",
            "custom_template": saved_template,
        })
    except (ValueError, OSError) as exc:
        return jsonify({
            "status": "error",
            "message": str(exc),
        }), 400


@app.route("/download", methods=["POST"])
def download():
    url = (request.form.get("url") or "").strip()
    lang = request.form.get("lang", "tr")
    if lang not in MESSAGES:
        lang = "tr"

    if not url:
        return jsonify({
            "status": "error",
            "message": MESSAGES[lang]["no_url"],
        }), 400

    folder_structure = request.form.get("folder_structure", "artist_album")
    service = request.form.get("service", "tidal")

    # Use the value loaded from the config file, not a template submitted
    # along with the download request.
    custom_template = load_settings()["custom_template"]

    task_id = str(uuid.uuid4())
    tasks[task_id] = {
        "status": "processing",
        "message": MESSAGES[lang]["processing"],
        "log": "",
    }

    thread = threading.Thread(
        target=run_download,
        args=(
            task_id,
            url,
            folder_structure,
            service,
            lang,
            custom_template,
        ),
        daemon=True,
    )
    thread.start()

    return jsonify({"status": "started", "task_id": task_id})


@app.route("/status/<task_id>", methods=["GET"])
def status(task_id):
    lang = request.args.get("lang", "tr")
    if lang not in MESSAGES:
        lang = "tr"

    task = tasks.get(task_id)
    if not task:
        return jsonify({
            "status": "error",
            "message": MESSAGES[lang]["not_found"],
        }), 404

    return jsonify(task)


@app.route("/files", methods=["GET"])
def list_files():
    files_list = []

    for root, _, files in os.walk(DOWNLOAD_DIR):
        for filename in files:
            if filename.lower().endswith(
                (".flac", ".mp3", ".m4a", ".ogg", ".wav")
            ):
                relative_dir = os.path.relpath(root, DOWNLOAD_DIR)
                if relative_dir == ".":
                    files_list.append(filename)
                else:
                    files_list.append(os.path.join(relative_dir, filename))

    return jsonify({"files": sorted(files_list)})
