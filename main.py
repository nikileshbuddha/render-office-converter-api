import base64
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

APP_NAME = "Render Office Converter API"
APP_VERSION = "1.0.0"

API_KEY = os.getenv("API_KEY", "").strip()
MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "120"))
CONVERSION_TIMEOUT_SECONDS = int(os.getenv("CONVERSION_TIMEOUT_SECONDS", "240"))
LIBREOFFICE_BIN = os.getenv("LIBREOFFICE_BIN", "libreoffice")

DEFAULT_ALLOWED_INPUTS = (
    "pdf,doc,docx,dot,dotx,rtf,odt,ott,txt,html,htm,"
    "ppt,pptx,pps,ppsx,pot,potx,odp,otp,"
    "xls,xlsx,xlsm,csv,tsv,ods,ots,"
    "odg,svg"
)
DEFAULT_ALLOWED_TARGETS = "pdf,docx,odt,txt,html,pptx,odp,xlsx,ods,csv"

ALLOWED_INPUT_EXTENSIONS = {
    item.strip().lower()
    for item in os.getenv("ALLOWED_INPUT_EXTENSIONS", DEFAULT_ALLOWED_INPUTS).split(",")
    if item.strip()
}

ALLOWED_TARGET_FORMATS = {
    item.strip().lower()
    for item in os.getenv("ALLOWED_TARGET_FORMATS", DEFAULT_ALLOWED_TARGETS).split(",")
    if item.strip()
}

# Browser calls are optional. Hostinger/server-side PHP usually will not need CORS.
CORS_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
]

app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    description="Private API to convert Office documents to PDF and selected office formats using LibreOffice headless mode.",
)

if CORS_ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ALLOWED_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )


class Base64ConvertRequest(BaseModel):
    filename: str = Field(..., examples=["presentation.pptx"])
    content_base64: str = Field(..., description="Base64 encoded file content")
    target_format: str = Field("pdf", examples=["pdf"])


def cleanup_path(path: str) -> None:
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.isfile(path):
            os.remove(path)
    except Exception:
        # Cleanup should never break the response.
        pass


def safe_filename(filename: str) -> str:
    filename = Path(filename or "uploaded_file").name
    filename = filename.replace(" ", "-")
    filename = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
    if not filename or filename in {".", ".."}:
        filename = "uploaded_file"
    return filename


def extension_of(filename: str) -> str:
    return Path(filename).suffix.lower().lstrip(".")


def require_api_key(x_api_key: str) -> None:
    if not API_KEY:
        raise HTTPException(status_code=500, detail="API_KEY is not configured on converter server.")
    if not x_api_key or x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid API key.")


def libreoffice_version() -> dict:
    resolved = shutil.which(LIBREOFFICE_BIN) or LIBREOFFICE_BIN
    try:
        result = subprocess.run(
            [LIBREOFFICE_BIN, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=20,
            text=True,
        )
        return {
            "available": result.returncode == 0,
            "binary": resolved,
            "stdout": result.stdout.strip(),
            "stderr": result.stderr.strip(),
        }
    except Exception as exc:
        return {
            "available": False,
            "binary": resolved,
            "error": str(exc),
        }


def validate_extension(ext: str) -> None:
    if ext not in ALLOWED_INPUT_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid input file type '.{ext}'. Allowed: {', '.join(sorted(ALLOWED_INPUT_EXTENSIONS))}",
        )


def validate_target(target_format: str) -> str:
    target_format = (target_format or "pdf").lower().strip().lstrip(".")
    if target_format not in ALLOWED_TARGET_FORMATS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid target format '{target_format}'. Allowed: {', '.join(sorted(ALLOWED_TARGET_FORMATS))}",
        )
    return target_format


async def save_upload_file(upload_file: UploadFile, destination: Path) -> int:
    total_size = 0
    max_bytes = MAX_FILE_SIZE_MB * 1024 * 1024

    with destination.open("wb") as buffer:
        while True:
            chunk = await upload_file.read(1024 * 1024)
            if not chunk:
                break
            total_size += len(chunk)
            if total_size > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"File too large. Maximum allowed size is {MAX_FILE_SIZE_MB} MB.",
                )
            buffer.write(chunk)

    if total_size <= 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    return total_size


def run_libreoffice_conversion(input_path: Path, output_dir: Path, target_format: str) -> tuple[Path, dict]:
    profile_dir = output_dir.parent / "lo-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    command = [
        LIBREOFFICE_BIN,
        "--headless",
        "--nologo",
        "--nofirststartwizard",
        "--nodefault",
        "--nolockcheck",
        f"-env:UserInstallation=file://{profile_dir}",
        "--convert-to",
        target_format,
        "--outdir",
        str(output_dir),
        str(input_path),
    ]

    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=CONVERSION_TIMEOUT_SECONDS,
            text=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=504, detail=f"Conversion timed out after {CONVERSION_TIMEOUT_SECONDS} seconds.") from exc

    debug = {
        "command": " ".join(command),
        "return_code": result.returncode,
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
    }

    if result.returncode != 0:
        return Path(""), debug

    converted_files = sorted(output_dir.glob(f"*.{target_format}"))
    if not converted_files:
        # Some LibreOffice filters may create a slightly different extension. Return the newest file if any.
        all_files = sorted([p for p in output_dir.iterdir() if p.is_file()], key=lambda p: p.stat().st_mtime, reverse=True)
        if all_files:
            return all_files[0], debug
        return Path(""), debug

    return converted_files[0], debug


def ensure_output_valid(path: Path, target_format: str) -> None:
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=500, detail="Converted output file was not generated.")
    if path.stat().st_size <= 0:
        raise HTTPException(status_code=500, detail="Converted output file is empty.")
    if target_format == "pdf":
        with path.open("rb") as f:
            if f.read(4) != b"%PDF":
                raise HTTPException(status_code=500, detail="Converted file is not a valid PDF.")


def media_type_for(target_format: str) -> str:
    return {
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "odt": "application/vnd.oasis.opendocument.text",
        "odp": "application/vnd.oasis.opendocument.presentation",
        "ods": "application/vnd.oasis.opendocument.spreadsheet",
        "html": "text/html",
        "txt": "text/plain",
        "csv": "text/csv",
    }.get(target_format, "application/octet-stream")


@app.get("/")
def root():
    return {
        "status": "running",
        "service": APP_NAME,
        "version": APP_VERSION,
        "docs": "/docs",
        "health": "/health",
        "convert_endpoint": "/convert",
    }


@app.get("/health")
def health():
    lo = libreoffice_version()
    return {
        "status": "ok" if lo.get("available") else "error",
        "libreoffice": lo,
        "max_file_size_mb": MAX_FILE_SIZE_MB,
        "conversion_timeout_seconds": CONVERSION_TIMEOUT_SECONDS,
    }


@app.get("/formats")
def formats():
    return {
        "recommended_target": "pdf",
        "allowed_input_extensions": sorted(ALLOWED_INPUT_EXTENSIONS),
        "allowed_target_formats": sorted(ALLOWED_TARGET_FORMATS),
        "note": "LibreOffice support depends on the input file and output filter. PDF is the safest target for DOC/DOCX/PPT/PPTX/XLS/XLSX.",
    }


@app.post("/convert")
async def convert(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    target_format: str = Form("pdf"),
    x_api_key: str = Header(default=""),
):
    require_api_key(x_api_key)
    target_format = validate_target(target_format)

    original_filename = safe_filename(file.filename or "uploaded_file")
    ext = extension_of(original_filename)
    validate_extension(ext)

    temp_dir = tempfile.mkdtemp(prefix="office-convert-")
    background_tasks.add_task(cleanup_path, temp_dir)

    temp_path = Path(temp_dir)
    input_path = temp_path / original_filename
    output_dir = temp_path / "output"
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        await save_upload_file(file, input_path)

        # If source is already requested target, return it directly.
        if ext == target_format:
            output_name = f"{Path(original_filename).stem}.{target_format}"
            return FileResponse(
                path=str(input_path),
                media_type=media_type_for(target_format),
                filename=output_name,
                background=background_tasks,
            )

        converted_path, debug = run_libreoffice_conversion(input_path, output_dir, target_format)

        if not converted_path or not converted_path.exists():
            return JSONResponse(
                status_code=500,
                content={
                    "status": "error",
                    "message": "LibreOffice conversion failed or did not generate output.",
                    "debug": debug,
                },
            )

        ensure_output_valid(converted_path, target_format)

        output_name = f"{Path(original_filename).stem}.{target_format}"
        return FileResponse(
            path=str(converted_path),
            media_type=media_type_for(target_format),
            filename=output_name,
            background=background_tasks,
        )

    except Exception:
        # If FastAPI handles HTTPException, background cleanup still runs because task is attached only to responses.
        # For exceptions before response construction, clean immediately and re-raise.
        cleanup_path(temp_dir)
        raise


@app.post("/convert/pdf")
async def convert_pdf(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    x_api_key: str = Header(default=""),
):
    return await convert(background_tasks=background_tasks, file=file, target_format="pdf", x_api_key=x_api_key)


@app.post("/convert/base64")
def convert_base64(payload: Base64ConvertRequest, x_api_key: str = Header(default="")):
    """Optional JSON endpoint. Useful for integrations that cannot send multipart/form-data.

    For normal Hostinger/PHP file uploads, use /convert instead. Multipart is better for heavy PPT files.
    """
    require_api_key(x_api_key)
    target_format = validate_target(payload.target_format)

    original_filename = safe_filename(payload.filename)
    ext = extension_of(original_filename)
    validate_extension(ext)

    temp_dir = tempfile.mkdtemp(prefix="office-convert-b64-")
    temp_path = Path(temp_dir)
    input_path = temp_path / original_filename
    output_dir = temp_path / "output"
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        try:
            file_bytes = base64.b64decode(payload.content_base64, validate=True)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid base64 content.") from exc

        max_bytes = MAX_FILE_SIZE_MB * 1024 * 1024
        if len(file_bytes) > max_bytes:
            raise HTTPException(status_code=413, detail=f"File too large. Maximum allowed size is {MAX_FILE_SIZE_MB} MB.")
        if not file_bytes:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")

        input_path.write_bytes(file_bytes)

        if ext == target_format:
            converted_path = input_path
            debug = {"message": "No conversion needed; input already matches target."}
        else:
            converted_path, debug = run_libreoffice_conversion(input_path, output_dir, target_format)

        if not converted_path or not converted_path.exists():
            return JSONResponse(
                status_code=500,
                content={
                    "status": "error",
                    "message": "LibreOffice conversion failed or did not generate output.",
                    "debug": debug,
                },
            )

        ensure_output_valid(converted_path, target_format)

        return {
            "status": "success",
            "filename": f"{Path(original_filename).stem}.{target_format}",
            "target_format": target_format,
            "content_base64": base64.b64encode(converted_path.read_bytes()).decode("ascii"),
        }
    finally:
        cleanup_path(temp_dir)
