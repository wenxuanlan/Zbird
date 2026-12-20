"""Independent, explicitly configured image generation; never sends messages."""
from __future__ import annotations

import base64
import io
import hashlib
import copy
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from threading import RLock
from urllib.parse import urlsplit
from uuid import uuid4
import warnings

import httpx
from PIL import Image

MAX_IMAGE = 32 * 1024 * 1024
MAX_JSON = 48 * 1024 * 1024

MODEL_CATALOG = {
    "moss": {"files": ("diffusion_models/moss_image_sft_int8_convrot.safetensors",
                       "text_encoders/qwen3.5_9b_w4a8_gptq.safetensors", "vae/flux2-vae_small.safetensors"),
             "references": True, "clip_type": "moss_image"},
    "anima": {"files": ("diffusion_models/anima-base-v1.0.safetensors",
                        "text_encoders/qwen_3_06b_base.safetensors", "vae/qwen_image_vae.safetensors"),
              "references": True, "clip_type": "stable_diffusion"},
}
LORA_CATALOG = {
    "anima_d3d": {"file": "loras/zb_anima_d3d_v1.safetensors", "model": "anima", "trigger": "@d3d"},
    "anima_munji": {"file": "loras/zb_anima_munji_v1.safetensors", "model": "anima", "trigger": "@muji_style"},
    "anima_lucent_bloom": {"file": "loras/zb_anima_lucent_bloom_v1.safetensors", "model": "anima", "trigger": "@Bstyle"},
    "moss_munji": {"file": "loras/zb_moss_munji_v1.safetensors", "model": "moss", "trigger": "@muji_style"},
}
ANIMA_REF_FILE = "loras/anima-role-ref-kv-v2.0.safetensors"
ANIMA_REF_NODES = ("__init__.py", "nodes.py", "apply.py", "native.py", "state.py")
MOSS_EDIT_FILE = "loras/moss_image_edit_lora_rank_64_bf16.safetensors"
UPSCALE_FILE = "upscale_models/RealESRGAN_x2plus.pth"


def _lora_path(root, name):
    from zhuniao import file_url
    path = root / name
    try:
        if any(file_url._linked(p) for p in (path, *path.parents)) or root.resolve() not in path.resolve().parents:
            raise ValueError("linked or outside models")
    except (OSError, ValueError, RuntimeError):
        raise ComfyError("lora_catalog_invalid", "LoRA清单无效，请检查配置") from None
    return path


def _styles(loras, model, catalog):
    if not isinstance(loras, list):
        raise ComfyError("lora_invalid", "loras 必须为字符串数组，使用风格ID或ID:权重")
    result = []
    for value in loras:
        if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_]*(?::[^\s:/\\]+)?", value):
            raise ComfyError("lora_invalid", "LoRA 只接受风格ID或ID:权重，不接受路径")
        identifier, separator, weight = value.partition(":")
        if identifier not in catalog:
            raise ComfyError("lora_unknown", "未知风格ID，请先调用 list_image_models")
        if catalog[identifier]["model"] != model:
            raise ComfyError("lora_model_mismatch", "风格与本次模型不兼容，请先调用 list_image_models")
        try:
            strength = float(weight) if separator else catalog[identifier].get("default_weight", 1)
        except ValueError:
            raise ComfyError("lora_invalid", "LoRA 权重必须是有限数值，范围[-100,100]") from None
        if not math.isfinite(strength) or not -100 <= strength <= 100:
            raise ComfyError("lora_invalid", "LoRA 权重必须是有限数值，范围[-100,100]")
        result.append({"id": identifier, "weight": strength})
    return result


def _style_prompt(prompt, styles, catalog):
    for trigger in dict.fromkeys(catalog[item["id"]]["trigger"] for item in styles):
        if trigger and trigger not in prompt:
            prompt += " " + trigger
    return prompt


def _url(value):
    if not isinstance(value, str) or len(value) > 8192 or any(ord(c) < 33 for c in value):
        raise ValueError("invalid URL")
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or parts.hostname not in ("127.0.0.1", "::1", "localhost")
            or parts.username is not None or parts.password is not None
            or any(c in value for c in "?#")):
        raise ValueError("invalid local URL")
    parts.port  # Validate the port even when no request is made.
    return value.rstrip("/")


def _read(response, limit, *, check=None):
    response.raise_for_status()
    length = response.headers.get("content-length")
    if length and int(length) > limit:
        raise ValueError("response too large")
    data = bytearray()
    for chunk in response.iter_bytes(chunk_size=65536):
        if check is not None:
            check()
        if len(data) + len(chunk) > limit:
            raise ValueError("response too large")
        data.extend(chunk)
    return bytes(data)


def _atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _image_extension(data):
    if not data or len(data) > MAX_IMAGE:
        raise ValueError("image too large")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as image:
            extension = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}[image.format]
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image.load()
    return extension


class ReferenceError(ValueError):
    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code


def _failure(code, stage, reason, *, submitted=False, **fields):
    diagnostic = {"error_code": code, "failure_stage": stage, **fields}
    suffix = "未自动重投；请先核查本地任务状态。" if submitted else "未提交生图请求。"
    return {"ok": False, **diagnostic, "payload": diagnostic,
            "text": f"生图失败（阶段：{stage}）：{reason}。{suffix}"}


DEFAULT_SETTINGS = {"max_reference_images": 10, "comfy_url": "http://127.0.0.1:8188",
                    "comfy_width": 768, "comfy_height": 768, "comfy_steps": 25,
                    "comfy_edit_steps": 30, "comfy_anima_steps": 30, "comfy_timeout": 1800, "comfy_upscale": False}


def _validate_settings(cfg):
    if type(cfg["comfy_upscale"]) is not bool or not isinstance(cfg["comfy_url"], str):
        raise ValueError("invalid settings")
    cfg["comfy_url"] = _url(cfg["comfy_url"].strip())
    for key in ("max_reference_images", "comfy_width", "comfy_height", "comfy_steps", "comfy_edit_steps", "comfy_anima_steps", "comfy_timeout"):
        value = cfg[key]
        if type(value) is not int or value < 1:
            raise ValueError("invalid settings")
        if key in ("comfy_width", "comfy_height") and (value > 16384 or value % 16):
            raise ValueError("invalid dimensions")
        if key in ("comfy_steps", "comfy_edit_steps", "comfy_anima_steps") and value > 10000:
            raise ValueError("invalid steps")
    return cfg


class ComfyError(ValueError):
    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code
        self.stage, self.submitted, self.prompt_id = "configuration", False, ""


def _comfy_file(item, kind, *, name_key="filename"):
    if not isinstance(item, dict) or item.get("type") != kind:
        raise ValueError("invalid local image")
    filename, subfolder = item.get(name_key), item.get("subfolder", "")
    for value in (filename, subfolder):
        if (not isinstance(value, str) or len(value) > 8192
                or any(ord(c) < 32 for c in value) or any(c in value for c in "\\:%?#")
                or value.startswith("/") or any(p in (".", "..") for p in value.split("/"))):
            raise ValueError("invalid local image path")
    if not filename or "/" in filename or (subfolder and any(not p for p in subfolder.split("/"))):
        raise ValueError("invalid local image path")
    return {"filename": filename, "subfolder": subfolder, "type": kind}


def _comfy_graph(cfg, prompt, size, uploaded):
    local_model = cfg.get("_local_model", "moss")
    styles = cfg.get("_loras", [])
    catalog = MODEL_CATALOG[local_model]
    if local_model == "anima" and len(uploaded) > 1:
        raise ComfyError("anima_reference_limit", "Anima角色参考仅支持单张图；两个参考参数合并后不得超过1张")
    lora_catalog = cfg["_lora_catalog"]
    prompt = _style_prompt(prompt, styles, lora_catalog)
    width, height = cfg["comfy_width"], cfg["comfy_height"]
    if size != "auto":
        width, height = map(int, size.split("x"))
        if any(v < 16 or v > 16384 or v % 16 for v in (width, height)):
            raise ComfyError("comfy_size_invalid", "本地生图宽高必须为16的倍数且不超过16384")
    if len(uploaded) > 10:
        raise ComfyError("comfy_reference_limit", "当前ComfyUI MOSS编辑节点最多支持10张参考图")
    graph = {}
    def node(key, class_type, **inputs):
        graph[key] = {"class_type": class_type, "inputs": inputs}
        return [key, 0]
    model = node("unet", "UNETLoader", unet_name=catalog["files"][0].split("/")[-1], weight_dtype="default")
    clip = node("clip", "CLIPLoader", clip_name=catalog["files"][1].split("/")[-1], type=catalog["clip_type"], device="default")
    vae = node("vae", "VAELoader", vae_name=catalog["files"][2].split("/")[-1])
    for index, style in enumerate(styles):
        model = node("style_" + str(index), "LoraLoaderModelOnly", model=model,
                     lora_name=lora_catalog[style["id"]]["file"][len("loras/"):], strength_model=style["weight"])
    if local_model == "anima" and uploaded:
        image = node("load_0", "LoadImage", image=uploaded[0])
        model = node("role_ref", "AnimaRoleRefKVApply", model=model, vae=vae, image=image,
                     adapter=ANIMA_REF_FILE.split("/")[-1], inject="cond only",
                     ref_megapixels=0.5625, sigma="auto", strength=1.0)
    if uploaded and local_model == "moss":
        model = node("lora", "LoraLoaderModelOnly", model=model,
                     lora_name=MOSS_EDIT_FILE.split("/")[-1], strength_model=1)
        model = node("slg", "SkipLayerGuidanceDiTSimple", model=model, double_layers="", single_layers="22", start_percent=0, end_percent=1)
        images = {}
        for i, name in enumerate(uploaded):
            loaded = node("load_" + str(i), "LoadImage", image=name)
            scaled = node("scale_" + str(i), "ImageScaleToTotalPixels", image=loaded, upscale_method="lanczos", megapixels=1, resolution_steps=16)
            images["images.image_" + str(i)] = scaled
        if size == "auto":
            node("size", "GetImageSize", image=["scale_0", 0])
            width, height = ["size", 0], ["size", 1]
        inputs = dict(clip=clip, vae=vae, edit_format="Moss-Image-Edit", image_strength=1, **images)
        positive = node("positive", "TextEncodeMOSSImageEdit", prompt=prompt, **inputs)
        negative = node("negative", "TextEncodeMOSSImageEdit", prompt="", **inputs)
    else:
        positive = node("positive", "CLIPTextEncode", clip=clip, text=prompt)
        negative = node("negative", "CLIPTextEncode", clip=clip, text="")
    latent = node("latent", "EmptyLatentImage" if local_model == "anima" else "EmptyFlux2LatentImage", width=width, height=height, batch_size=1)
    sampled = node("sample", "KSampler", model=model, positive=positive, negative=negative, latent_image=latent,
                   seed=uuid4().int & ((1 << 64) - 1), steps=cfg["comfy_anima_steps" if local_model == "anima" else "comfy_edit_steps" if uploaded else "comfy_steps"],
                   cfg=4 if uploaded or styles or local_model == "anima" else 2.5,
                   sampler_name="euler" if uploaded or local_model == "anima" else "er_sde",
                   scheduler="normal" if uploaded else "simple", denoise=1)
    decoded = node("decode", "VAEDecode", samples=sampled, vae=vae)
    if cfg["comfy_upscale"]:
        upscale_model = node("upscale_model", "UpscaleModelLoader", model_name=UPSCALE_FILE.split("/")[-1])
        decoded = node("upscale", "ImageUpscaleWithModel", upscale_model=upscale_model, image=decoded)
    node("save", "SaveImage", images=decoded, filename_prefix="zb_" + uuid4().hex)
    return graph


class ImageGeneration:
    def __init__(self, ctx):
        self.ctx = ctx
        self.path = ctx.paths.config_dir / "image-generation.json"
        self.lock = RLock()

    def _settings(self):
        if not self.path.exists():
            return dict(DEFAULT_SETTINGS)
        cfg = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            raise ValueError("invalid settings")
        return _validate_settings({k: cfg.get(k, default) for k, default in DEFAULT_SETTINGS.items()})

    def get_settings(self):
        with self.lock:
            cfg = self._settings()
            return {**cfg, **self._catalog_settings()}

    def _catalog_raw(self):
        try:
            with (self.ctx.paths.config_dir / "image-loras.json").open("rb") as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("catalog too large")
            return raw
        except FileNotFoundError:
            return None

    @staticmethod
    def _revision(raw):
        return "missing" if raw is None else hashlib.sha256(raw).hexdigest()

    def _catalog_settings(self):
        try:
            raw = self._catalog_raw()
            revision = self._revision(raw)
            catalog = self._parse_catalog(raw)
            root = self.ctx.paths.root / "tools" / "ComfyUI" / "models"
            return {"lora_catalog": catalog, "lora_revision": revision,
                    "lora_files": [{"file": name, "exists": (root / name).is_file()}
                                   for name in dict.fromkeys(item["file"] for item in catalog.values())],
                    "lora_catalog_error": None}
        except Exception:
            return {"lora_catalog": None, "lora_revision": locals().get("revision"),
                    "lora_files": [], "lora_catalog_error": "LoRA清单无效，请检查配置"}

    def save_settings(self, payload):
        if isinstance(payload, dict) and {"lora_catalog", "lora_revision"} & payload.keys():
            if set(payload) != {"lora_catalog", "lora_revision"} or not isinstance(payload["lora_revision"], str):
                raise ValueError("invalid catalog settings")
            with self.lock:
                raw = self._catalog_raw()
                if self._revision(raw) != payload["lora_revision"]:
                    return {"ok": False, "error_code": "lora_revision_conflict",
                            "detail": "LoRA清单已更改，请刷新后重试"}
                self._parse_catalog(raw)  # Never silently repair an unreadable or invalid catalog.
                catalog = self._validate_catalog(copy.deepcopy(payload["lora_catalog"]))
                data = (json.dumps(catalog, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
                if len(data) > 1024 * 1024:
                    raise ValueError("catalog too large")
                # Recheck after validation/serialization, before replacing the catalog.
                if self._revision(self._catalog_raw()) != payload["lora_revision"]:
                    return {"ok": False, "error_code": "lora_revision_conflict",
                            "detail": "LoRA清单已更改，请刷新后重试"}
                _atomic(self.ctx.paths.config_dir / "image-loras.json", data)
                return self.get_settings()
        if not isinstance(payload, dict) or set(payload) - set(DEFAULT_SETTINGS):
            raise ValueError("invalid settings")
        with self.lock:
            cfg = self._settings()
            cfg.update(payload)
            cfg = _validate_settings(cfg)
            _atomic(self.path, (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            return self.get_settings()

    def _lora_catalog(self):
        try:
            return self._parse_catalog(self._catalog_raw())
        except Exception:
            raise ComfyError("lora_catalog_invalid", "LoRA清单无效，请检查配置") from None

    def _parse_catalog(self, raw):
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate key")
                result[key] = value
            return result
        def invalid_constant(value):
            raise ValueError("invalid number")
        catalog = ({key: dict(value, default_weight=1) for key, value in LORA_CATALOG.items()}
                   if raw is None else json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique,
                                                  parse_constant=invalid_constant))
        return self._validate_catalog(catalog)

    def _validate_catalog(self, catalog):
        if not isinstance(catalog, dict):
            raise ValueError("invalid catalog")
        root = self.ctx.paths.root / "tools" / "ComfyUI" / "models"
        for identifier, item in catalog.items():
            if (not re.fullmatch(r"[a-z][a-z0-9_]*", identifier) or not isinstance(item, dict)
                    or not {"file", "model", "trigger"} <= item.keys()
                    or item.keys() - {"file", "model", "trigger", "default_weight", "description"}):
                raise ValueError("invalid entry")
            name = item["file"]
            if (not isinstance(name, str) or not name.startswith("loras/") or not name.endswith(".safetensors")
                    or any(c in name for c in (chr(92), ":")) or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in name)
                    or any(not part or part in (".", "..") or part.endswith((" ", ".")) for part in name.split("/"))
                    or item["model"] not in ("moss", "anima") or not isinstance(item["trigger"], str)):
                raise ValueError("invalid fields")
            if not isinstance(item.setdefault("description", ""), str):
                raise ValueError("invalid description")
            weight = item.setdefault("default_weight", 1)
            if type(weight) not in (int, float) or not -100 <= weight <= 100 or not math.isfinite(weight):
                raise ValueError("invalid weight")
            _lora_path(root, name)
        return catalog

    def list_image_models(self):
        try:
            return self._list_image_models(self._lora_catalog())
        except ComfyError:
            return _failure("lora_catalog_invalid", "configuration", "LoRA清单无效，请检查配置")

    def _list_image_models(self, catalog):
        root = self.ctx.paths.root / "tools" / "ComfyUI" / "models"
        def presence(files):
            missing = [name for name in files if not (root / name).is_file()]
            return {"files_present": not missing, "missing": missing}
        models = [{"id": identifier, "reference_images": item["references"],
                   "lora_ids": [name for name, style in catalog.items() if style["model"] == identifier],
                   **presence(item["files"])} for identifier, item in MODEL_CATALOG.items()]
        loras = [{"id": identifier, "model": item["model"], "trigger": item["trigger"], "description": item["description"], "suggested_weight": item["default_weight"],
                  **presence([item["file"]])} for identifier, item in catalog.items()]
        payload = {"models": models, "loras": loras, "default": "本地MOSS（moss）",
                   "optional": {"moss_edit": presence([MOSS_EDIT_FILE]), "anima_role_ref": presence([ANIMA_REF_FILE]),
                                "anima_role_ref_extension": {"files_present": all((root.parent / "custom_nodes" / "anima-role-ref-kv" / name).is_file() for name in ANIMA_REF_NODES)},
                                "x2": presence([UPSCALE_FILE])}}
        return {"ok": True, "payload": payload,
                "text": "本地模型/风格固定目录文件检查：" + json.dumps(payload, ensure_ascii=False) +
                        "。Anima支持单图角色参考，MOSS支持指令编辑。请按目标画面选择合适的LoRA。files_present为本地文件状态。"}

    def _preflight(self, cfg, has_references):
        files = list(MODEL_CATALOG[cfg["_local_model"]]["files"])
        files.extend(cfg["_lora_catalog"][item["id"]]["file"] for item in cfg["_loras"])
        if has_references:
            files.append(ANIMA_REF_FILE if cfg["_local_model"] == "anima" else MOSS_EDIT_FILE)
        if cfg["comfy_upscale"]:
            files.append(UPSCALE_FILE)
        root = self.ctx.paths.root / "tools" / "ComfyUI" / "models"
        for item in cfg["_loras"]:
            _lora_path(root, cfg["_lora_catalog"][item["id"]]["file"])
        missing = list(dict.fromkeys(name for name in files if not (root / name).is_file()))
        if missing:
            raise ComfyError("comfy_model_files_missing", "本地所选必需文件缺失：" + "、".join(missing))

        if has_references and cfg["_local_model"] == "anima":
            extension = root.parent / "custom_nodes" / "anima-role-ref-kv"
            missing = [name for name in ANIMA_REF_NODES if not (extension / name).is_file()]
            if missing:
                raise ComfyError("anima_reference_extension_missing", "Anima角色参考扩展必需文件缺失（custom_nodes/anima-role-ref-kv）：" + "、".join(missing))

    def _comfy(self, cfg, prompt, size, references):
        from zhuniao.execution import current
        from zhuniao.tools import TOOLS
        prompt_id = str(uuid4())
        started = time.monotonic()
        submitted = False
        stage = "comfy_upload"
        _comfy_graph(cfg, prompt, size, ["validate"] * len(references))

        def check():
            remaining = 30
            context = current()
            if context is not None:
                remaining = min(remaining, context.budget.check())
                spec = TOOLS.get("generate_image")
                if spec is None or not context.permits(spec):
                    raise ComfyError("comfy_permission_revoked", "本地生图权限已撤销")
            elapsed = time.monotonic() - started
            if elapsed >= cfg["comfy_timeout"]:
                raise ComfyError("comfy_timeout", "本地生图等待超时，可在设置调整超时秒数")
            if cfg["comfy_timeout"] < elapsed + remaining:
                remaining = cfg["comfy_timeout"] - elapsed
            return remaining

        with httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as client:
            def request(method, path, *, limit=MAX_JSON, **kwargs):
                with client.stream(method, cfg["comfy_url"] + path, timeout=check(), **kwargs) as response:
                    response.raise_for_status()
                    raw = _read(response, limit, check=check)
                check()
                return raw

            try:
                if cfg["_local_model"] == "anima" and references:
                    stage = "comfy_node_check"
                    try:
                        info = json.loads(request("GET", "/object_info/AnimaRoleRefKVApply"))
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code == 404:
                            raise ComfyError("anima_reference_node_missing", "AnimaRoleRefKVApply节点查询返回404，请检查扩展加载与ComfyUI版本") from None
                        raise
                    entry = info.get("AnimaRoleRefKVApply") if isinstance(info, dict) else None
                    if not isinstance(entry, dict):
                        raise ComfyError("anima_reference_node_missing", "AnimaRoleRefKVApply节点未注册，请检查扩展加载并重启ComfyUI")
                    inputs = entry.get("input", {})
                    required = inputs.get("required", {}) if isinstance(inputs, dict) else {}
                    optional = inputs.get("optional", {}) if isinstance(inputs, dict) else {}
                    fields = {**required, **optional} if isinstance(required, dict) and isinstance(optional, dict) else {}
                    compatible = {"model", "vae", "image", "adapter", "inject", "ref_megapixels", "sigma", "strength"} <= fields.keys()
                    for key, value in (("adapter", ANIMA_REF_FILE.split("/")[-1]), ("inject", "cond only"), ("sigma", "auto")):
                        spec = fields.get(key)
                        compatible = compatible and isinstance(spec, list) and bool(spec) and isinstance(spec[0], list) and value in spec[0]
                    if not compatible:
                        raise ComfyError("anima_reference_node_incompatible", "AnimaRoleRefKVApply节点接口或adapter列表不兼容，请检查扩展版本与参考权重")
                    stage = "reference"
                    resolved = []
                    for index, identifier in enumerate(references, 1):
                        try:
                            resolved.append(self._reference(identifier))
                        except Exception as exc:
                            from zhuniao.execution import BudgetExceeded
                            if isinstance(exc, BudgetExceeded):
                                raise
                            error = exc if isinstance(exc, ReferenceError) else ReferenceError("reference_unavailable", "参考图读取或验证失败")
                            error.reference_index = index
                            raise error from None
                    references[:] = resolved
                stage = "comfy_upload"
                uploaded = []
                for name, data, mime in references:
                    unique = "zb_" + uuid4().hex + Path(name).suffix
                    result = json.loads(request("POST", "/upload/image",
                        files={"image": (unique, data, mime)}, data={"type": "input", "overwrite": "false"}))
                    params = _comfy_file(result, "input", name_key="name")
                    uploaded.append((params["subfolder"] + "/" if params["subfolder"] else "") + params["filename"])
                graph = _comfy_graph(cfg, prompt, size, uploaded)
                stage = "comfy_submit"
                check()
                submitted = True  # Even an uncertain transport result must retain this local UUID.
                result = json.loads(request("POST", "/prompt",
                    json={"prompt": graph, "prompt_id": prompt_id, "client_id": str(uuid4())}))
                if (not isinstance(result, dict) or result.get("prompt_id") != prompt_id
                        or result.get("error") or result.get("node_errors")):
                    raise ComfyError("comfy_submit_invalid", "本地任务提交未获有效确认")
                stage = "comfy_history"
                while True:
                    check()
                    history = json.loads(request("GET", "/history/" + prompt_id))
                    if not isinstance(history, dict):
                        raise ComfyError("comfy_history_invalid", "本地任务状态无效")
                    record = history.get(prompt_id)
                    if record is not None:
                        if not isinstance(record, dict) or not isinstance(record.get("status"), dict):
                            raise ComfyError("comfy_history_invalid", "本地任务状态无效")
                        status = record["status"]
                        messages = status.get("messages", [])
                        if (status.get("status_str") == "error" or any(
                                isinstance(m, (list, tuple)) and m and m[0] in ("execution_error", "execution_interrupted")
                                for m in messages)):
                            raise ComfyError("comfy_execution_failed", "本地生图执行失败")
                        if status.get("completed") is True:
                            if status.get("status_str") != "success":
                                raise ComfyError("comfy_execution_failed", "本地生图执行失败")
                            break
                    time.sleep(min(1, check()))
                stage = "comfy_output"
                outputs = record.get("outputs", {}).get("save", {}).get("images")
                if not isinstance(outputs, list) or not outputs:
                    raise ComfyError("comfy_output_missing", "本地任务未返回本次保存节点的图片")
                items = []
                for output in outputs:
                    check()
                    try:
                        params = _comfy_file(output, "output")
                        data = request("GET", "/view", params=params, limit=MAX_IMAGE)
                        items.append({"b64_json": base64.b64encode(data).decode("ascii")})
                    except Exception as exc:
                        from zhuniao.execution import BudgetExceeded
                        if isinstance(exc, (BudgetExceeded, ComfyError)):
                            raise
                        items.append({"comfy_error": True})
                check()
                return items, prompt_id
            except BaseException as exc:
                if submitted:
                    # Cleanup bypasses expired budget, but can only touch our locally generated UUID.
                    for path, body in (("/queue", {"delete": [prompt_id]}),
                                       ("/interrupt", {"prompt_id": prompt_id})):
                        try:
                            with client.stream("POST", cfg["comfy_url"] + path, json=body, timeout=5) as response:
                                _read(response, MAX_JSON)
                        except Exception:
                            pass
                from zhuniao.execution import BudgetExceeded
                if isinstance(exc, (BudgetExceeded, ReferenceError)):
                    raise
                if not isinstance(exc, Exception):
                    raise
                error = exc if isinstance(exc, ComfyError) else ComfyError("comfy_request_failed", "本地生图通信或响应校验失败")
                error.stage, error.submitted, error.prompt_id = stage, submitted, prompt_id if submitted else ""
                raise error from None

    def _reference(self, reference):
        from zhuniao.execution import BudgetExceeded
        if reference in ("current:1", "current:2"):
            from zhuniao.vision import get_current_image
            try:
                data = get_current_image(reference)
            except BudgetExceeded:
                raise
            except Exception:
                raise ReferenceError("reference_current_unavailable", "本轮预览不可用，请重发或引用图片") from None
        elif reference.startswith("#"):
            from zhuniao import file_url, gallery
            from zhuniao.paths import media_file
            roots = (self.ctx.paths.gallery_dir, self.ctx.paths.workspace_dir / "generated")
            row = gallery.get(int(reference[1:]))
            if not row:
                raise ReferenceError("reference_record_missing", "图库记录不存在")
            path = media_file(roots[0], row["file"])
            if any(file_url._linked(p) for p in (path, *path.parents)):
                raise ReferenceError("reference_path_linked", "参考图路径含链接或重解析点")
            path = path.resolve()
            if not any(root.resolve() in path.parents for root in roots):
                raise ReferenceError("reference_path_outside", "参考图路径不在允许范围内")
            try:
                with path.open("rb") as stream:
                    data = stream.read(MAX_IMAGE + 1)
            except FileNotFoundError:
                raise ReferenceError("reference_file_missing", "参考图文件不存在") from None
            except PermissionError:
                raise ReferenceError("reference_permission_denied", "参考图文件无读取权限") from None
            except OSError:
                raise ReferenceError("reference_read_failed", "参考图文件读取失败") from None
        else:
            from zhuniao import execution, work_grants
            from zhuniao.outbound_gate import current_operation
            from zhuniao.tools import TOOLS, workspace
            context = execution.current()
            policy = context.file_policy if context is not None else work_grants.snapshot()

            def check():
                if context is not None:
                    context.budget.check()
                    spec = TOOLS.get("generate_image")
                    if spec is None or not context.permits(spec):
                        raise ReferenceError("reference_permission_denied", "生图权限已撤销")
                token = current_operation()
                if token is not None:
                    token.gate.check(token)
                work_grants.require(policy)

            try:
                with work_grants.operation(policy), workspace._LOCK:
                    check()
                    _, path, _ = workspace._target(reference)
                    info = workspace._need_file(path)
                    if info.st_size > MAX_IMAGE:
                        raise ReferenceError("reference_too_large", "参考图数据超过大小限制")
                    check()
                    with path.open("rb") as stream:
                        data = stream.read(MAX_IMAGE + 1)
                    check()
            except workspace._Bad as exc:
                code = {"not_found": "reference_file_missing", "outside_root": "reference_path_outside",
                        "reparse": "reference_path_linked", "hardlink": "reference_path_linked"}.get(exc.code, "reference_path_invalid")
                raise ReferenceError(code, "工作目录参考图路径不可用") from None
            except work_grants.PolicyDenied as exc:
                raise ReferenceError(exc.code, "工作目录授权已失效") from None
            except PermissionError:
                raise ReferenceError("reference_permission_denied", "参考图文件无读取权限") from None
            except OSError:
                raise ReferenceError("reference_read_failed", "参考图文件读取失败") from None
        if not data:
            raise ReferenceError("reference_empty", "参考图数据为空")
        if len(data) > MAX_IMAGE:
            raise ReferenceError("reference_too_large", "参考图数据超过大小限制")
        try:
            extension = _image_extension(data)
        except BudgetExceeded:
            raise
        except Exception:
            raise ReferenceError("reference_image_invalid", "参考图不是受支持的 PNG/JPEG/WebP 或图片已损坏") from None
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}[extension]
        return ("reference" + extension, data, mime)

    def generate_image(self, prompt, size="auto", reference_image="", *, where_key="", reference_images=..., image_model="default", loras=...):
        if (not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 32000
                or not isinstance(size, str) or (size != "auto" and not re.fullmatch(r"[1-9][0-9]{0,4}x[1-9][0-9]{0,4}", size))):
            return _failure("invalid_parameters", "validation", "需要非空 prompt 和 auto 或 宽x高 size")
        stage = "configuration"
        submitted = False
        local_prompt_id = ""
        local_model, styles = None, []
        try:
            with self.lock:
                cfg = self._settings()
            if not isinstance(image_model, str) or image_model not in ("default", "moss", "anima"):
                return _failure("image_model_invalid", "validation", "image_model只接受default/moss/anima")
            if loras is ...:
                loras = []
            if not isinstance(loras, list):
                return _failure("lora_invalid", "validation", "loras必须为字符串数组")
            local_model = "moss" if image_model == "default" else image_model
            catalog = self._lora_catalog()
            styles = _styles(loras, local_model, catalog)
            cfg = dict(cfg, _local_model=local_model, _loras=styles, _lora_catalog=catalog)
            stage = "reference_validation"
            if reference_images is ...:
                reference_images = []
            if (not isinstance(reference_image, str) or not isinstance(reference_images, list)
                    or any(not isinstance(r, str) or not r.strip() or not (
                        re.fullmatch(r"(?:#[1-9][0-9]{0,18}|current:[12])", r)
                        or re.fullmatch(r"(?!#|current:)(?:[a-zA-Z]:[\\/])?[^:\x00-\x1f]+", r))
                           for r in ([reference_image] if reference_image else []) + reference_images)):
                return _failure("reference_invalid", stage, "参考图接受工作目录内本地路径、图库 #编号、本轮 current:1/current:2，不接受 URL；reference_images 必须为字符串数组")
            identifiers = ([reference_image] if reference_image else []) + reference_images
            if local_model == "anima" and len(identifiers) > 1:
                raise ComfyError("anima_reference_limit", "Anima角色参考仅支持单张图；两个参考参数合并后不得超过1张")
            if len(identifiers) > 10:
                raise ComfyError("comfy_reference_limit", "当前ComfyUI MOSS编辑节点最多支持10张参考图")
            if len(identifiers) > cfg["max_reference_images"]:
                return _failure("reference_limit_exceeded", stage, f"参考图数量超过配置上限 {cfg['max_reference_images']}")
            self._preflight(cfg, bool(identifiers))
            _comfy_graph(cfg, prompt, size, ["validate"] * len(identifiers))
            references = []
            stage = "reference"
            for reference_index, identifier in enumerate([] if local_model == "anima" else identifiers, 1):
                try:
                    references.append(self._reference(identifier))
                except Exception as exc:
                    from zhuniao.execution import BudgetExceeded
                    if isinstance(exc, BudgetExceeded):
                        raise
                    code = exc.code if isinstance(exc, ReferenceError) else "reference_unavailable"
                    reason = str(exc) if isinstance(exc, ReferenceError) else "参考图读取或验证失败"
                    return _failure(code, stage, f"第{reference_index}张参考图：{reason}", reference_index=reference_index)
            if local_model == "anima":
                references = list(identifiers)
            stage = "configuration"
            items, local_prompt_id = self._comfy(cfg, prompt, size, references)
            submitted = True
            if not isinstance(items, list) or not items:
                raise ValueError("invalid image list")
            from zhuniao import file_url, gallery
            from zhuniao.execution import BudgetExceeded
            images = []
            details = []
            for index, item in enumerate(items, 1):
                entry = {"index": index, "status": "failed"}
                images.append(entry)
                item_stage = "image_decode"
                try:
                    if isinstance(item, dict) and item.get("comfy_error"):
                        item_stage = "download"
                        raise ValueError("local image retrieval failed")
                    encoded = item["b64_json"]
                    if not isinstance(encoded, str) or len(encoded) > ((MAX_IMAGE + 2) // 3) * 4:
                        raise ValueError("image too large")
                    data = base64.b64decode(encoded, validate=True)
                    item_stage = "image_decode"
                    extension = _image_extension(data)
                    matches = [i for i, reference in enumerate(references, 1) if data == reference[1]]
                    if matches:
                        entry.update(status="unchanged", reference_indices=matches)
                        details.append(f"第{index}项 unchanged：与参考图{matches}字节完全相同，未另存，未确认编辑；不可作为生成图发送。")
                        continue
                    item_stage = "save"
                    destination = self.ctx.paths.workspace_dir / "generated" / (uuid4().hex + extension)
                    if any(file_url._linked(p) for p in (destination.parent, *destination.parent.parents)):
                        raise ValueError("generated dir is linked")
                    _atomic(destination, data)
                    entry.update(path=str(destination.resolve()), status="saved", gallery_registered=False)
                    item_stage = "gallery"
                    gid = gallery.add(entry["path"], copy=False, from_who="image-generation", kind="生成", reason="独立生图插件生成")
                    if not gid:
                        raise ValueError("gallery insert failed")
                    entry.update(gallery_id=gid, gallery_registered=True)
                    details.append(f"第{index}项已保存：{entry['path']}；图库编号：#{gid}。")
                except Exception as exc:
                    if isinstance(exc, BudgetExceeded):
                        raise
                    reasons = {"download": ("download_failed", "图片下载失败"),
                               "image_decode": ("image_invalid", "图片解码或 PNG/JPEG/WebP 格式校验失败"),
                               "save": ("save_failed", "图片保存失败"),
                               "gallery": ("gallery_failed", "已保存但图库登记失败")}
                    code, reason = reasons[item_stage]
                    entry.update(error_code=code, failure_stage=item_stage)
                    if "path" in entry:
                        entry["status"] = "gallery_failed"
                    details.append(f"第{index}项失败（阶段：{item_stage}）：{reason}。" +
                                   (f"已保存：{entry['path']}。" if "path" in entry else ""))
            saved = [entry for entry in images if "path" in entry]
            legacy = ({k: saved[0][k] for k in ("path", "gallery_id", "gallery_registered") if k in saved[0]}
                      if saved else {})
            text = "已保存生成结果。" if saved else "本次没有保存新的生成结果。"
            text += f"共{len(images)}项，保存{len(saved)}项，unchanged {sum(e['status'] == 'unchanged' for e in images)}项，失败{sum(e['status'] in ('failed', 'gallery_failed') for e in images)}项。"
            diagnostic = ({} if saved else
                          {"error_code": "image_results_failed" if any(e["status"] == "failed" for e in images)
                           else "no_changed_images", "failure_stage": "results"})
            local_fields = {"local_model": local_model, "loras": styles, "prompt_id": local_prompt_id}
            text += "本次local_model：" + (local_model or "moss") + "；loras：" + json.dumps(styles, ensure_ascii=False) + "。"
            return {"ok": bool(saved), **legacy, **diagnostic, **local_fields, "payload": {"images": images, **legacy, **diagnostic, **local_fields},
                    "text": text + "\n" + "\n".join(detail for entry, detail in sorted(zip(images, details), key=lambda pair: "path" not in pair[0]))
                    + "\n尚未发送。结果图不自动附给模型；需要查看时可主动调用 read_image，需要发送时可用上述已保存路径调用 send_image，无需先查看；unchanged 表示与参考图相同。"
                    + ("未自动重试；本地任务编号：" + local_prompt_id + "。")}
        except Exception as exc:
            from zhuniao.execution import BudgetExceeded
            if isinstance(exc, BudgetExceeded):
                raise
            if isinstance(exc, ReferenceError):
                index = getattr(exc, "reference_index", 1)
                return _failure(exc.code, "reference", f"第{index}张参考图：{exc}", reference_index=index)
            if isinstance(exc, ComfyError):
                fields = {"local_model": local_model, "loras": styles}
                if exc.prompt_id:
                    fields["prompt_id"] = exc.prompt_id
                diagnostic = {"error_code": exc.code, "failure_stage": exc.stage, **fields}
                suffix = ("未自动重投；请按本地任务编号核查：" + exc.prompt_id + "。" if exc.submitted else "未提交本地生图任务。")
                return {"ok": False, **diagnostic, "payload": diagnostic, "text": str(exc) + "。本次local_model：" + (local_model or "moss") + "；loras：" + json.dumps(styles, ensure_ascii=False) + "。" + suffix}
            if stage == "configuration":
                code, reason = "configuration_invalid", "配置读取或校验失败"
            else:
                code, reason = "reference_unavailable", "参考图读取或验证失败"
            return _failure(code, stage, reason, submitted=submitted)



def create(ctx):
    plugin = ImageGeneration(ctx)
    ctx.register_tool("list_image_models", "查看模型、LoRA、兼容关系、触发词、建议权重和本地文件状态。", [],
                      plugin.list_image_models, scope="生图", danger=False)
    ctx.register_tool("generate_image", "每次生图必须使用至少一个与模型兼容的 LoRA。先调用 list_image_models，根据目标画面选择模型和 LoRA，通过 image_model、loras 传入。Anima适合二次元绘图和单图角色参考，MOSS适合绘图和指令编辑。将完整需求写入 prompt，参考图使用 reference_images。生成结果保存后不自动附图；需要查看时可主动调用 read_image，需要发送时可用已保存路径调用 send_image，无需先查看。",
                      [{"name": "prompt", "type": "string", "required": True, "description": "完整绘图描述"},
                       {"name": "size", "type": "string", "default": "auto", "description": "auto 或宽x高，例如1024x1024"},
                       {"name": "reference_image", "type": "string", "default": "", "description": "单张参考图：工作目录内本地路径、图库#编号或本轮current:1/2；优先使用reference_images，合并计数。"},
                       {"name": "reference_images", "type": "array", "default": [], "description": "参考图数组：工作目录内本地路径（绝对或相对）、图库#编号或本轮current:1/2（预览图），顺序对应prompt中的第1/2图。Anima合计1张，MOSS默认最多10张，可在设置调整。"},
                       {"name": "image_model", "type": "string", "default": "default", "description": "moss或anima：本次使用的本地模型；default固定使用本地MOSS。"},
                       {"name": "loras", "type": "array", "default": [], "description": '必须传入至少一个与模型兼容的 LoRA，按顺序填写ID或ID:权重，如["anima_d3d:0.8"]；省略权重使用清单建议值。'}],
                      plugin.generate_image, scope="生图", danger=True)
    return plugin
