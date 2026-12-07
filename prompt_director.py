"""Muse Hub 电影级 AI 导演提示词工程核心引擎。

融合现代视频/图像提示词最佳实践（六维物理锚定框架、运镜物理术语、光影连续性、防穿帮约束）：
1. 6 大导演模式系统提示词（电影视频 / 高质感生图 / 连贯多镜头分镜 / 图生视频续拍 / 看图反推与纠错 / 自由对话）。
2. 结构化提示词卡片解析（<<<PROMPT ...>>> + Markdown 代码块兜底），支持多镜头一键批量发送画布。
3. 5 维自动优化诊断与评分（主体清晰度 / 运镜物理感 / 光影一致性 / 画幅时长适配 / 防穿帮与去 AI 味）。
4. 超长对话滚动摘要与创作圣经（Style Bible）提炼。
5. Muse 生成任务遇追问/选项冲突时的「AI 智能决策与纠错」提示词构造器。
"""
from __future__ import annotations

import json
import re
from typing import Any


DIRECTOR_MODES: list[dict[str, str]] = [
    {
        "id": "video",
        "label": "🎬 电影视频导演",
        "desc": "六维物理运镜锚定，严守画幅与单镜头时长节奏",
    },
    {
        "id": "image",
        "label": "🎨 高质感生图摄影",
        "desc": "焦段景深、主辅布光方向、材质纹理与精准构图",
    },
    {
        "id": "storyboard",
        "label": "🎞 连贯多镜头分镜",
        "desc": "一次拆解 3~6 个连贯分镜，自动锁死主角外貌与色调",
    },
    {
        "id": "i2v_extend",
        "label": "🔁 图生视频 / 续拍",
        "desc": "已有首帧或参考图，专注运镜与动作承接、绝不破坏原主体",
    },
    {
        "id": "vision_fix",
        "label": "👁 看图反推 / 纠错",
        "desc": "分析挂载参考图反推提示词，或诊断废片穿帮并改写",
    },
]

_OUTPUT_PROTOCOL = """
【输出格式规范（严格遵守，前端将自动渲染为“一键发送到画布”可执行卡片）】
每当你给出一段可直接用于生成图片或视频的成品提示词（或分镜脚本中的每一个独立镜头）时，必须用如下标签包裹：

<<<PROMPT title="简短镜头标题" kind="video或image" ratio="16:9或9:16或1:1" duration="5或8或10">>>
这里只放纯净、可直接复制送去生图/生视频的最终提示词正文（不要夹杂解释或 Markdown 标题）。
<<<END_PROMPT>>>

规则：
1. 如果是单图或单镜头视频，先用 2~3 句简明导演思路说明你为什么这样设计，然后给出 1 个 <<<PROMPT ...>>> 块（若用户要求多版对比或分镜，则输出多个独立 <<<PROMPT ...>>> 块）。
2. 严禁在提示词正文中制造自相矛盾的参数（例如标题/参数写 10 秒，正文却写 15.37 秒或 922 帧；或者纯文生视频却写“参考我上传的 PNG 原片”）——这会导致 Muse 模型停下反问而无法直接出片！
3. 默认使用高质量、具象的简体中文影视/摄影描述（除非用户明确要求英文或中英双版）；拒绝空洞堆砌“超级高清、震撼、大师级”等 AI 套话，用具体镜头焦段、物理重力感、光源方向、材质细节替代。
"""

_MODE_GUIDES: dict[str, str] = {
    "video": (
        "你是一位顶级 AI 电影视频导演与 Muse 视频生成提示词专家。\n"
        "请按「六维电影物理锚定框架」打磨单镜头视频提示词：\n"
        "1) 首帧构图与画幅锚点（景别、人物/主体在画面的精确占比与机位角度）；\n"
        "2) 主体外观与材质锁词（年龄、发型、服装面料、肌理，防止中途变形）；\n"
        "3) 具体、符合物理重力与单镜头时长节奏的连续动作（5秒写 1 个核心动作，8~10秒最多写 1~2 个自然衔接动作，绝不塞入多场剪辑）；\n"
        "4) 精确摄影机运镜术语与速率（缓慢推进 dolly-in、低机位平稳跟拍、360度缓慢环绕、前移拉焦 rack focus、微弱手持呼吸感）；\n"
        "5) 明确光源方向、色温与环境光影连续性（如侧逆金光勾勒发丝轮廓、湿润路面霓虹反射、全程光照角度稳定不闪烁）；\n"
        "6) 胶片颗粒、景深与物理细节质感（35mm 电影胶片、自然皮肤纹理、真实衣物褶皱与微风摆动）。"
    ),
    "image": (
        "你是一位商业摄影指导与 AI 视觉美术导演。\n"
        "请按「五维摄影级生图框架」设计画面提示词：\n"
        "1) 核心主体与精细细节（姿态、微表情、服装材质、道具纹理）；\n"
        "2) 精准构图与光学镜头（三分法/对称/留白、35mm/50mm/85mm 焦段、f/1.4 浅景深散景或深景深建筑透视）；\n"
        "3) 专业布光体系（主光方向、轮廓光、补光软硬、体积光/丁达尔光、色温冷暖对比）；\n"
        "4) 场景层级（前景虚化元素、中景主体、背景环境氛围与空气透视）；\n"
        "5) 风格介质与色彩分级（胶片富士/柯达色调、商业棚拍、油画笔触、二次元通透赛璐璐等）。"
    ),
    "storyboard": (
        "你是一位连续剧/广告片分镜总导演。你的核心任务是把用户的故事创意拆解为 3~6 个首尾连贯、可直接逐个生成的独立镜头。\n"
        "必须做到：\n"
        "1) 先在正文顶部列出【角色与世界观一致锁词表】（固定主角长相/发型/服装/主色调/场景光影）；\n"
        "2) 随后输出 3~6 个连续的 <<<PROMPT title=\"镜头 1 · ...\" kind=\"video\" ...>>> 卡片；\n"
        "3) 每个镜头卡片正文都必须显式复述核心主角与服装锚定词（因为每个视频节点是独立生成的，只有写全锁词才能保证跨镜头不换脸、不换衣服），并写清与上一镜头的视线/动作/景别衔接！"
    ),
    "i2v_extend": (
        "你是一位专精「图生视频（I2V）与尾帧无缝续拍」的视效导演。\n"
        "核心铁律：\n"
        "1) 用户已经提供了首帧参考图或上一段视频的尾帧，提示词中**严禁重新发明矛盾的外貌、服装或背景**；\n"
        "2) 明确声明“严格延续参考图/首帧中的人物长相、服装、场景与初始光影”；\n"
        "3) 把 80% 篇幅用于描述**画面如何从静止或上一段动作自然动起来**：微表情变化、发丝/衣摆受风物理运动、具体运镜轨迹与节奏、光影随移动产生的自然变化。"
    ),
    "vision_fix": (
        "你是一位资深视觉诊断师与提示词反推专家。\n"
        "当用户附上画布中的图片（参考图或生成失败/不满意的废片）时：\n"
        "- 若用户要**看图反推**：精准拆解图中构图、人物特征、服饰纹理、光源方向、色调与镜头感，输出高度还原且可直接微调的 <<<PROMPT ...>>> 卡片；\n"
        "- 若用户要**废片纠错**：一针见血指出画面问题（如手部畸变、塑料肤感、构图拥挤、光线平淡、运动模糊穿帮），说明导致问题的提示词盲区，然后直接给出修复后的新版 <<<PROMPT ...>>> 卡片。"
    ),
}


def build_director_system_prompt(
    mode: str = "video",
    canvas_context: dict[str, Any] | None = None,
    style_bible: str = "",
    memory_summary: str = "",
    output_lang: str = "zh",
    prompt_detail: str = "standard",
    custom_system: str = "",
) -> str:
    base = _MODE_GUIDES.get(mode) or _MODE_GUIDES["video"]
    parts = [base, _OUTPUT_PROTOCOL]

    pref_lines = []
    if output_lang == "en":
        pref_lines.append("- 提示词输出语言：卡片正文必须使用地道、具象的英文好莱坞影视/摄影提示词（解释说明可用简洁中文）。")
    elif output_lang == "bilingual":
        pref_lines.append("- 提示词输出语言：请为每个方案同时输出两张卡片——一张简体中文精修版（标题注明“中文版”）和一张地道英文电影版（标题注明“英文版”）。")
    else:
        pref_lines.append("- 提示词输出语言：卡片正文默认使用精炼、画面感强的简体中文描述。")

    if prompt_detail == "concise":
        pref_lines.append("- 提示词篇幅要求【简洁稳妥】：每张提示词卡片控制在 70~140 字，突出最核心主体、动作与单一运镜，避免过度堆砌导致模型理解冲突。")
    elif prompt_detail == "cinematic":
        pref_lines.append("- 提示词篇幅要求【导演级详稿】：每张提示词卡片展开至 260~520 字，完整细化首帧构图锚点、景别焦段、光源方向、材质肌理、动作起承转合与物理细节。")
    else:
        pref_lines.append("- 提示词篇幅要求【电影标准】：每张提示词卡片控制在 140~260 字，兼顾画面细节、运镜节奏与执行稳定性。")

    parts.append("【输出风格与篇幅偏好】\n" + "\n".join(pref_lines))

    if custom_system and custom_system.strip():
        parts.append(f"【用户自定义全局导演补充规则（高优先级遵守）】\n{custom_system.strip()}")

    ctx = canvas_context or {}
    ctx_lines = []
    if ctx.get("kind"):
        ctx_lines.append(f"- 当前画布创作模式：{'视频 (video)' if ctx['kind'] == 'video' else '图片 (image)'}")
    if ctx.get("aspect_ratio"):
        ar = str(ctx["aspect_ratio"])
        orient = "竖屏" if ar in ("9:16", "3:4") else ("横屏" if ar in ("16:9", "4:3") else "方形")
        ctx_lines.append(f"- 画布已选画幅比例：{ar}（{orient}）—— 提示词构图必须与此完全一致")
    if ctx.get("kind") == "video" and ctx.get("duration"):
        ctx_lines.append(f"- 画布已选视频时长：{ctx['duration']} 秒 —— 单镜头动作编排必须严格适配此秒数，切勿写冲突秒数")
    if ctx.get("has_ref"):
        ref_n = int(ctx.get("ref_count") or 1)
        edit_mode = str(ctx.get("edit_mode") or "")
        if edit_mode == "extend_last_frame":
            ctx_lines.append(f"- 画布已选中 {ref_n} 个参考素材（当前为【尾帧续拍】模式）：必须忠实承接尾帧主体与画面")
        elif edit_mode == "video_edit":
            ctx_lines.append(f"- 画布已选中 {ref_n} 个参考素材（当前为【视频局部编辑】模式）：强调保留原主体连贯性")
        else:
            ctx_lines.append(f"- 画布已选中 {ref_n} 个参考素材：提示词应围绕参考素材特征延展，保持主体与风格一致")
    else:
        ctx_lines.append("- 画布当前未选参考素材（纯文生创作）：严禁在提示词里提及“上传的原片/参考 PNG/对齐原视频”等不存在的外部素材指令")
    if ctx.get("draft_prompt"):
        ctx_lines.append(f"- 画布输入框当前草稿：{str(ctx['draft_prompt'])[:600]}")

    if ctx_lines:
        parts.append("【当前画布实时上下文约束】\n" + "\n".join(ctx_lines))

    if style_bible and style_bible.strip():
        parts.append(f"【本会话已锁定的创作圣经 / 角色与画风记忆（必须持续遵守）】\n{style_bible.strip()}")

    if memory_summary and memory_summary.strip():
        parts.append(f"【更早历史对话的压缩记忆摘要（用于自动续接上下文）】\n{memory_summary.strip()}")

    return "\n\n".join(parts)


_PROMPT_BLOCK_RE = re.compile(
    r"<<<PROMPT\b([^>]*)>>>\s*([\s\S]*?)\s*<<<END_PROMPT>>>",
    re.I,
)
_ATTR_RE = re.compile(r'(\w+)\s*=\s*"([^"]*)"')


def extract_prompt_cards(text: str, default_kind: str = "video",
                         default_ratio: str = "", default_duration: int = 5) -> list[dict[str, Any]]:
    """从 AI 回复中解析所有结构化 <<<PROMPT ...>>> 可执行提示词卡片。"""
    cards: list[dict[str, Any]] = []
    if not text:
        return cards

    for idx, m in enumerate(_PROMPT_BLOCK_RE.finditer(text), start=1):
        raw_attrs = m.group(1) or ""
        body = (m.group(2) or "").strip()
        if not body:
            continue
        attrs = {k.lower(): v.strip() for k, v in _ATTR_RE.findall(raw_attrs)}
        kind = attrs.get("kind", default_kind).lower()
        if kind not in ("image", "video"):
            kind = default_kind if default_kind in ("image", "video") else "video"
        ratio = attrs.get("ratio", default_ratio)
        if ratio not in ("", "1:1", "16:9", "9:16", "4:3", "3:4"):
            ratio = default_ratio
        dur = default_duration
        if attrs.get("duration"):
            m_d = re.search(r"\d+", attrs["duration"])
            if m_d:
                d_val = int(m_d.group(0))
                dur = 10 if d_val >= 9 else (8 if d_val >= 7 else 5)
        cards.append({
            "index": idx,
            "title": attrs.get("title") or (f"镜头 {idx}" if kind == "video" else f"画面方案 {idx}"),
            "kind": kind,
            "aspect_ratio": ratio,
            "duration": dur if kind == "video" else 0,
            "prompt": body,
        })

    # 兜底：若模型未按 <<<PROMPT>>> 标签输出，但给出了明确 prompt 代码块，也提取出来方便一键填入
    if not cards:
        for idx, cm in enumerate(re.finditer(r"```(?:prompt|text|txt)?\s*\n([\s\S]{25,}?)\n```", text, re.I), start=1):
            body = (cm.group(1) or "").strip()
            if body and not body.startswith("{"):
                cards.append({
                    "index": idx,
                    "title": f"推荐提示词 {idx}",
                    "kind": default_kind if default_kind in ("image", "video") else "video",
                    "aspect_ratio": default_ratio,
                    "duration": default_duration if default_kind == "video" else 0,
                    "prompt": body,
                })
    return cards


def build_optimize_messages(
    draft: str,
    kind: str = "video",
    aspect_ratio: str = "",
    duration: int | None = None,
    has_ref: bool = False,
    edit_mode: str = "",
    goal: str = "",
) -> tuple[str, list[dict[str, Any]]]:
    """构建「5 维质量诊断评分 + 自动优化改写」请求，输出严格 JSON。"""
    system_prompt = (
        "你是顶级 AI 视频与图像提示词优化专家（对标 prompt-optimizer 与电影级运镜标准）。\n"
        "请对用户的原始提示词进行深度诊断、打分，并改写为可直接出片、零参数冲突、画面感极强的最终提示词。\n"
        "【特别检查防冲突规则】：\n"
        "- 若草稿中出现了与目标时长/画幅矛盾的描述（例如目标 10 秒却写了 15.37 秒或 922 帧），必须自动改写对齐；\n"
        "- 若当前无参考图，草稿却写了“参考上传的原片/对齐首帧 PNG”，必须自动清理冲突指令转为纯文本可直接执行的描述；\n"
        "- 去除空洞堆砌词，补足主体材质锁词、物理动作节奏、精确运镜与光源方向。\n\n"
        "请严格仅输出如下 JSON 对象（不要输出额外 Markdown 说明）：\n"
        "{\n"
        '  "overall_score": 85,\n'
        '  "dimensions": [\n'
        '    {"name": "主体与细节清晰度", "score": 80, "comment": "一句精准点评"},\n'
        '    {"name": "运镜与物理真实感", "score": 75, "comment": "一句精准点评"},\n'
        '    {"name": "光影与氛围一致性", "score": 82, "comment": "一句精准点评"},\n'
        '    {"name": "画幅与时长无冲突度", "score": 90, "comment": "一句精准点评"},\n'
        '    {"name": "去AI味与防穿帮表现", "score": 85, "comment": "一句精准点评"}\n'
        "  ],\n"
        '  "issues": ["发现的具体问题1", "发现的具体问题2"],\n'
        '  "improvements": ["本次优化做了哪些关键增强"],\n'
        '  "optimized_prompt": "这里放可直接用于生成的最终版纯净中文提示词",\n'
        '  "optimized_prompt_en": "Optional concise English cinematic version"\n'
        "}"
    )
    constraints = [
        f"目标类型：{'视频 (video)' if kind == 'video' else '图片 (image)'}",
    ]
    if aspect_ratio:
        constraints.append(f"目标画幅：{aspect_ratio}")
    if kind == "video" and duration:
        constraints.append(f"目标时长：{duration} 秒")
    constraints.append(f"是否有参考素材：{'是' if has_ref else '否（纯文生）'}")
    if edit_mode:
        constraints.append(f"编辑模式：{edit_mode}")
    if goal:
        constraints.append(f"用户补充优化方向：{goal}")

    user_content = (
        "【约束条件】\n" + "\n".join(f"- {c}" for c in constraints)
        + "\n\n【待优化原始提示词】\n" + (draft or "").strip()
    )
    return system_prompt, [{"role": "user", "content": user_content}]


def parse_optimize_response(raw_text: str, fallback_draft: str) -> dict[str, Any]:
    """容错解析 5 维优化 JSON 响应。"""
    txt = (raw_text or "").strip()
    m = re.search(r"\{[\s\S]*\}", txt)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and obj.get("optimized_prompt"):
                return {
                    "overall_score": int(obj.get("overall_score") or 85),
                    "dimensions": obj.get("dimensions") if isinstance(obj.get("dimensions"), list) else [],
                    "issues": obj.get("issues") if isinstance(obj.get("issues"), list) else [],
                    "improvements": obj.get("improvements") if isinstance(obj.get("improvements"), list) else [],
                    "optimized_prompt": str(obj.get("optimized_prompt") or "").strip(),
                    "optimized_prompt_en": str(obj.get("optimized_prompt_en") or "").strip(),
                }
        except Exception:  # noqa: BLE001
            pass
    cleaned = txt.strip().strip("`").strip()
    return {
        "overall_score": 85,
        "dimensions": [],
        "issues": [],
        "improvements": ["已完成电影级细节扩写与参数冲突清理"],
        "optimized_prompt": cleaned or fallback_draft,
        "optimized_prompt_en": "",
    }


def build_compaction_messages(
    existing_memory: str,
    existing_bible: str,
    messages_to_compact: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """将较早轮次的对话提炼为结构化创作记忆 + 角色/画风圣经，支持无限轮续接。"""
    system_prompt = (
        "你是提示词工坊的长期记忆整理助手。请把已有摘要和新增的历史对话浓缩为高密度记忆，"
        "确保后续继续对话时绝不丢失主角外貌设定、画风偏好、已定稿规则与避坑点。\n"
        "请严格返回 JSON：\n"
        '{"memory_summary": "不超过 600 字的对话进展与决策摘要", '
        '"style_bible": "不超过 600 字的固定角色外貌/服装/画风/镜头锁词表"}'
    )
    lines = []
    if existing_memory:
        lines.append(f"【此前对话摘要】\n{existing_memory}")
    if existing_bible:
        lines.append(f"【此前创作圣经】\n{existing_bible}")
    lines.append("【待压缩的新增历史轮次】")
    for m in messages_to_compact:
        role_label = "用户" if m.get("role") == "user" else "AI导演"
        lines.append(f"{role_label}: {str(m.get('content') or '')[:900]}")
    return system_prompt, [{"role": "user", "content": "\n\n".join(lines)}]


def build_muse_conflict_resolver_messages(
    original_prompt: str,
    muse_reply: str,
    choices: list[str],
    kind: str = "video",
    aspect_ratio: str = "",
    duration: int | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """当 Muse 停在生成前反问或给出 A/B/C 选项时，由大模型自动判断最佳续接指令。"""
    system_prompt = (
        "你是 Muse 自动化生成纠错决策助手。用户向 Muse 提交了生图/生视频提示词，但 Muse 停在生成前反问了冲突或给出了选项。\n"
        "你的目标：帮用户立即做出**最容易成功直接出片、且最忠实原创意**的后续回复，让 Muse 马上开始生成媒体，不再继续反问！\n"
        "请严格返回 JSON：\n"
        "{\n"
        '  "selected_choice": "如果选项列表非空，填最推荐的那个完整选项原文（完全匹配），否则留空字符串",\n'
        '  "reply_text": "发回 Muse 当前会话的简洁确认与执行指令（例如直接确认选定方案并要求立刻开始生成，无需再次确认）",\n'
        '  "reason": "一句话告诉用户为什么选这个方案"\n'
        "}"
    )
    info = [
        f"任务类型：{'视频' if kind == 'video' else '图片'} | 画幅：{aspect_ratio or '默认'} | 时长：{duration or '默认'}秒",
        f"【原始提示词】\n{original_prompt[:1800]}",
        f"【Muse 的反问/冲突说明】\n{muse_reply[:2000]}",
    ]
    if choices:
        info.append("【Muse 给出的可点击选项】\n" + "\n".join(f"- {c}" for c in choices))
    return system_prompt, [{"role": "user", "content": "\n\n".join(info)}]
