from __future__ import annotations

import math
from typing import Any

from app.config import ProviderConfig
from app.providers.tuzi_image_models import GPT_IMAGE_25_1K, GPT_IMAGE_25_1K_SIZES, GPT_IMAGE_25_OFFICIAL_MODELS
from app.schemas import ProviderModelOperationInfo, ProviderOperationField, ProviderOperationOption, VideoGenerationRequest


class CapabilityValidationError(ValueError):
    pass


def build_model_operations(provider_config: ProviderConfig, model_name: str) -> list[ProviderModelOperationInfo]:
    ptype = provider_config.provider_type
    duration_options = _model_duration_options(provider_config, model_name)
    timeout_default = _positive_number(provider_config.extra.get("default_timeout_sec"), 900.0)
    poll_default = _positive_number(provider_config.extra.get("default_poll_interval_sec"), 5.0)

    if ptype == "tuzi_sora":
        return _tuzi_sora_operations(timeout_default, poll_default, duration_options)
    if ptype == "tuzi_veo":
        return _tuzi_veo_operations(timeout_default, poll_default, duration_options)
    if ptype == "tuzi_image":
        return _tuzi_image_operations(timeout_default, poll_default, model_name)
    if ptype == "vertex_veo":
        return _simple_video_operations(timeout_default, duration_options, 4, "1280x720", include_neg_fps=True)
    if ptype == "openai_compatible":
        return _simple_video_operations(timeout_default, duration_options, 4, "854x480", include_neg_fps=True, include_seed=True)
    return _simple_video_operations(timeout_default, duration_options, 4, "1280x720", max_duration=None)


def apply_operation_defaults_and_validate(
    request: VideoGenerationRequest, operations: list[ProviderModelOperationInfo]
) -> str:
    if not operations:
        request.operation = request.operation or "generate"
        return request.operation

    operation_id = request.operation or next((op.id for op in operations if op.is_default), operations[0].id)
    operation = next((op for op in operations if op.id == operation_id), None)
    if not operation:
        raise CapabilityValidationError(f"Unsupported operation: {operation_id}")

    request.operation = operation.id
    for field in operation.fields:
        value = request.provider_options.get(field.key) if field.target == "provider_options" else getattr(request, field.key, None)
        value_was_empty = _is_empty_value(value)
        if value_was_empty and field.default is not None:
            value = field.default
            if field.target == "provider_options":
                request.provider_options[field.key] = value
            else:
                setattr(request, field.key, value)
        if field.required and _is_empty_value(value):
            raise CapabilityValidationError(f"Missing required field: {field.key}")
        if field.input_type == "number" and not _is_empty_value(value):
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError) as error:
                raise CapabilityValidationError(f"Invalid number for {field.key}") from error
            if isinstance(value, bool) or not math.isfinite(number):
                raise CapabilityValidationError(f"Invalid finite number for {field.key}")
            if field.min is not None and number < field.min:
                raise CapabilityValidationError(f"{field.key} must be >= {field.min}")
            if field.max is not None and number > field.max:
                raise CapabilityValidationError(f"{field.key} must be <= {field.max}")
            if field.step:
                steps = (number - (field.min or 0)) / field.step
                if not math.isfinite(steps) or not math.isclose(steps, round(steps), rel_tol=0, abs_tol=1e-9):
                    raise CapabilityValidationError(f"{field.key} must match step {field.step}")
        if not value_was_empty and field.input_type == "select" and field.options:
            if str(value) not in {opt.value for opt in field.options} and value != field.default:
                raise CapabilityValidationError(f"Unsupported value for {field.key}")
    return operation.id


def _is_empty_value(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or (isinstance(value, list) and not value)


def _positive_number(value: Any, fallback: float) -> float:
    try:
        parsed = float(value)
        return parsed if parsed > 0 else fallback
    except (TypeError, ValueError):
        return fallback


def _opts(*items: str | tuple[str, str]) -> list[ProviderOperationOption]:
    return [ProviderOperationOption(value=it[0], label=it[1]) if isinstance(it, tuple) else ProviderOperationOption(value=it, label=it) for it in items]


def _field(
    key: str,
    label: str,
    *,
    target: str = "request",
    input_type: str = "text",
    required: bool = False,
    default: Any = None,
    placeholder: str | None = None,
    help_text: str | None = None,
    min_value: float | None = None,
    max_value: float | None = None,
    step: float | None = None,
    options: list[ProviderOperationOption] | None = None,
) -> ProviderOperationField:
    return ProviderOperationField(
        key=key, label=label, target=target, input_type=input_type, required=required, default=default,  # type: ignore[arg-type]
        placeholder=placeholder, help_text=help_text, min=min_value, max=max_value, step=step, options=options or [],
    )


def _po(key: str, label: str, input_type: str = "text", **kw: Any) -> ProviderOperationField:
    return _field(key, label, target="provider_options", input_type=input_type, **kw)


def _prompt_field(label: str = "提示词", placeholder: str | None = None) -> ProviderOperationField:
    return _field("prompt", label, input_type="textarea", required=True, placeholder=placeholder)


def _timeout_field(default: float, *, key: str = "timeout_sec", label: str = "超时(s)", min_value: float = 30) -> ProviderOperationField:
    return _po(key, label, "number", default=default, min_value=min_value, step=1)


def _poll_field(default: float) -> ProviderOperationField:
    return _po("poll_interval_sec", "轮询间隔(s)", "number", default=default, min_value=1, step=1)


def _resolution_field(default: str = "1280x720") -> ProviderOperationField:
    return _field("resolution", "分辨率", input_type="select", required=True, default=default, options=_opts(("1280x720", "1280x720 (横屏)"), ("720x1280", "720x1280 (竖屏)")))


def _orientation_mode_field() -> ProviderOperationField:
    return _po("orientation_mode", "视频方向", "select", required=True, default="auto", help_text="自动时优先按首张参考图推断横向/纵向", options=_opts(("auto", "自动"), ("landscape", "横向"), ("portrait", "纵向")))


def _duration_field(default: int, max_value: float | None, options: list[int]) -> ProviderOperationField:
    resolved = default if not options or default in options else options[0]
    return _field("duration_sec", "时长(秒)", input_type="number", required=True, default=resolved, min_value=1, max_value=max_value, step=1, options=_opts(*[(str(i), f"{i}s") for i in options]))


def _normalize_duration_options(raw: Any) -> list[int]:
    if not isinstance(raw, list):
        return []
    out: set[int] = set()
    for item in raw:
        try:
            if (parsed := int(item)) > 0:
                out.add(parsed)
        except (TypeError, ValueError):
            continue
    return sorted(out)


def _model_duration_options(provider_config: ProviderConfig, model_name: str) -> list[int]:
    model = next((m for m in provider_config.models if m.name == model_name), None)
    if not model or not model.extra:
        return []
    for key in ("duration_options", "duration_sec_options"):
        if key in model.extra:
            return _normalize_duration_options(model.extra.get(key))
    return []


def _tuzi_sora_operations(timeout_default: float, poll_default: float, duration_options: list[int]) -> list[ProviderModelOperationInfo]:
    rest_submit = [
        _duration_field(10, 20, duration_options),
        _resolution_field(),
        _orientation_mode_field(),
        _po("input_reference_file_ids", "参考图文件", "file_list", help_text="支持多张图片，网关会以 multipart 文件形式转发给 Tuzi"),
        _po("watermark", "添加水印", "boolean", default=False),
        _timeout_field(timeout_default),
        _poll_field(poll_default),
    ]
    return [
        ProviderModelOperationInfo(id="generate", display_name="文生/图生视频", description="调用 Tuzi Sora 异步生成视频", is_default=True,
                                   fields=[_prompt_field(), *rest_submit, _po("character_create", "自动创建角色", "boolean", default=False)]),
        ProviderModelOperationInfo(id="storyboard", display_name="故事板生成", description="使用镜头分段提示词，自动创建角色信息",
                                   fields=[_prompt_field("故事板提示词", "例：Scene 1: ...\\nScene 2: ..."), *rest_submit, _po("character_create", "自动创建角色", "boolean", default=True)]),
        ProviderModelOperationInfo(id="remix", display_name="视频 Remix", description="基于已存在视频 ID 生成新版本",
                                   fields=[_prompt_field("Remix 提示词"), _po("source_video_id", "源视频 ID", required=True, placeholder="输入要 remix 的视频 ID"), _timeout_field(timeout_default), _poll_field(poll_default)]),
        ProviderModelOperationInfo(id="create_character", display_name="创建角色", description="从已有视频任务提取角色（无视频输出）",
                                   fields=[_po("character_model", "角色模型", "select", default="sora-2-character", options=_opts(("sora-2-character", "Sora 2 Character"), ("sora-2-pro-character", "Sora 2 Pro Character"))),
                                           _po("character_from_task", "来源任务 ID", required=True, placeholder="输入已有视频任务 ID"),
                                           _po("character_timestamps", "角色时间点", placeholder="例如 0,3（可选）")]),
    ]


def _tuzi_veo_operations(timeout_default: float, poll_default: float, duration_options: list[int]) -> list[ProviderModelOperationInfo]:
    return [
        ProviderModelOperationInfo(
            id="generate", display_name="生成视频", description="调用 Tuzi Veo 异步生成", is_default=True,
            fields=[
                _prompt_field(),
                _duration_field(8, 20, duration_options),
                _field("resolution", "分辨率", input_type="select", required=True, default="1280x720",
                       help_text="4K 输出由所选模型决定；提交给 Tuzi 的 size 仅使用 1280x720 或 720x1280。", options=_opts(("1280x720", "横屏"), ("720x1280", "竖屏"))),
                _orientation_mode_field(),
                _po("start_frame_file_id", "首帧图片", "file", help_text="可选。用于首尾帧模式中的起始帧"),
                _po("end_frame_file_id", "尾帧图片", "file", help_text="可选。仅在已提供首帧时生效"),
                _po("input_reference_file_ids", "参考图文件", "file_list", help_text="支持多张图片，网关会以 multipart 文件形式转发给 Tuzi"),
                _po("watermark", "添加水印", "boolean", default=False),
                _timeout_field(timeout_default),
                _poll_field(poll_default),
            ],
        )
    ]


def _tuzi_image_operations(timeout_default: float, poll_default: float, model_name: str) -> list[ProviderModelOperationInfo]:
    lower_name = model_name.lower()
    is_official = lower_name in GPT_IMAGE_25_OFFICIAL_MODELS
    if is_official:
        ratio_field = _field("resolution", "输出尺寸", input_type="select", required=True, default="auto",
                             help_text="官方支持 auto 或满足约束的自定义尺寸；这里列出官方文档中的常用尺寸。",
                             options=_opts(("auto", "自动"), ("1024x1024", "1024x1024（方形）"), ("1536x1024", "1536x1024（横向）"),
                                           ("1024x1536", "1024x1536（纵向）"), ("2048x2048", "2048x2048（2K 方形）"),
                                           ("2048x1152", "2048x1152（2K 横向）"), ("3840x2160", "3840x2160（4K 横向，实验性）"),
                                           ("2160x3840", "2160x3840（4K 纵向，实验性）")))
    elif lower_name == GPT_IMAGE_25_1K:
        ratio_field = _field("resolution", "画面比例", input_type="select", required=True, default="16:9",
                             options=_opts(*[(r, f"{r} ({s})") for r, s in GPT_IMAGE_25_1K_SIZES.items()]))
    else:
        ratio_field = _field("resolution", "画面比例", input_type="select", required=True, default="16:9",
                             options=_opts("1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9"))

    if lower_name.endswith("-async"):
        return [ProviderModelOperationInfo(
            id="generate", display_name="生成图片", description="调用 Tuzi /v1/videos 异步生成图片任务", is_default=True,
            fields=[_prompt_field(), ratio_field,
                    _po("input_reference_file_ids", "参考图文件", "file_list", help_text="可选。支持多张参考图。"),
                    _po("input_references", "参考图 URL", "string_list", help_text="可选。每行一个 URL。"),
                    _timeout_field(timeout_default, label="总超时(s)"), _poll_field(poll_default)],
        )]

    submit_timeout = _timeout_field(timeout_default, key="submit_timeout_sec", label="提交超时(s)", min_value=10)
    mask_field = _po("mask_file_id", "遮罩图", "file", help_text="可选。透明区域会被重绘")
    if is_official:
        shared = lambda: [
            _po("quality", "生成质量", "select", required=True, default="auto", options=_opts(("auto", "自动"), ("low", "低"), ("medium", "中"), ("high", "高"), ("xhigh", "超高"), ("max", "最高"))),
            _po("background", "背景", "select", required=True, default="auto", options=_opts(("auto", "自动"), ("opaque", "不透明"), ("transparent", "透明")), help_text="透明背景仅支持 PNG 或 WebP。"),
            _po("output_format", "输出格式", "select", required=True, default="png", options=_opts(("png", "PNG"), ("jpeg", "JPEG"), ("webp", "WebP"))),
            _po("output_compression", "输出压缩率", "number", min_value=0, max_value=100, step=1, help_text="仅 JPEG 或 WebP 使用；0–100，默认 100。"),
            _po("moderation", "内容审核", "select", required=True, default="auto", options=_opts(("auto", "标准"), ("low", "较宽松"))),
            _po("n", "生成张数", "number", required=True, default=1, min_value=1, max_value=10, step=1),
            _po("user", "终端用户标识", help_text="可选，用于服务商的滥用监测。"),
        ]
        gen_fields = [_prompt_field(), ratio_field, *shared(), submit_timeout, _po("image_file_ids", "参考图文件", "file_list")]
        edit_fields = [_prompt_field(), ratio_field, _po("image_file_ids", "编辑图片", "file_list", required=True, help_text="可上传一张或多张待编辑图片"),
                       _po("input_fidelity", "输入保真度", "select", options=_opts(("", "服务商默认"), ("low", "低"), ("high", "高"))), *shared(), mask_field, submit_timeout]
    else:
        resp_fmt = lambda: _po("response_format", "返回格式", "select", default="url", options=_opts(("url", "URL"), ("b64_json", "Base64")))
        gen_fields = [_prompt_field(), ratio_field, _po("image_file_ids", "参考图文件", "file_list", help_text="可选。上传的图片会作为生成参考图。"),
                      _po("image", "参考图 URL / Base64", "string_list", help_text="可选。支持 URL 或 base64，支持多条。"), resp_fmt(), submit_timeout]
        edit_fields = [_prompt_field(), ratio_field, _po("image_file_ids", "编辑图片", "file_list", required=True, help_text="可上传一张或多张待编辑图片"),
                       mask_field, resp_fmt(), _po("user", "终端用户标识"), submit_timeout]

    return [
        ProviderModelOperationInfo(id="generate", display_name="生成图片", description="调用 Tuzi image/generations 同步生图", is_default=True, fields=gen_fields),
        ProviderModelOperationInfo(id="edit", display_name="编辑图片", description="调用 Tuzi image/edits 同步编辑", fields=edit_fields),
    ]


def _simple_video_operations(
    timeout_default: float, duration_options: list[int], default_duration: int, default_resolution: str,
    *, max_duration: float | None = 20, include_neg_fps: bool = False, include_seed: bool = False,
) -> list[ProviderModelOperationInfo]:
    fields: list[ProviderOperationField] = [_prompt_field()]
    if include_neg_fps:
        fields.append(_field("negative_prompt", "负向提示词", input_type="textarea"))
    fields.extend([_duration_field(default_duration, max_duration, duration_options), _resolution_field(default_resolution)])
    if include_neg_fps:
        fields.append(_field("fps", "FPS", input_type="number", required=True, default=24, min_value=1, max_value=120, step=1))
    if include_seed:
        fields.append(_field("seed", "随机种子", input_type="number", step=1))
    fields.append(_timeout_field(timeout_default))
    return [ProviderModelOperationInfo(id="generate", display_name="生成视频", is_default=True, fields=fields)]
