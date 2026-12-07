"""AI 导演提示词工坊、外部多模型 API 中心与 Muse 追问续接测试。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import MuseEngine, MuseModelRefusalError
from llm_providers import (
    BUILTIN_MUSE_PROVIDER_ID,
    LLMProviderStore,
    _split_think_tags,
    mask_api_key,
)
from prompt_director import (
    build_director_system_prompt,
    build_muse_conflict_resolver_messages,
    build_optimize_messages,
    extract_prompt_cards,
    parse_optimize_response,
)
from prompt_studio_store import PromptStudioStore


def test_llm_provider_store_crud_and_masking(tmp_path):
    pfile = tmp_path / "llm_providers.json"
    st = LLMProviderStore(str(pfile))
    pub = st.list_public()
    assert pub["providers"][0]["id"] == BUILTIN_MUSE_PROVIDER_ID
    assert pub["defaults"]["chat_provider_id"] == BUILTIN_MUSE_PROVIDER_ID

    created = st.create({
        "name": "DeepSeek 官方",
        "protocol": "openai",
        "base_url": "https://api.deepseek.com/v1/chat/completions",
        "api_key": "sk-secret-1234567890abcd",
        "models": "deepseek-chat\ndeepseek-reasoner, deepseek-chat",
    })
    assert created["base_url"] == "https://api.deepseek.com/v1"
    assert created["api_key_masked"] == "sk-s***abcd"
    assert "1234567890" not in created["api_key_masked"]
    assert created["models"] == ["deepseek-chat", "deepseek-reasoner"]

    # 新增第一个带模型的外部渠道后自动升级默认引擎
    defs = st.get_defaults()
    assert defs["chat_provider_id"] == created["id"]
    assert defs["chat_model"] == "deepseek-chat"

    # 更新留空 api_key 时必须保留原明文密钥
    st.update(created["id"], {"name": "DeepSeek 主力", "api_key": ""})
    raw = st.get_raw(created["id"])
    assert raw["api_key"] == "sk-secret-1234567890abcd"
    assert raw["name"] == "DeepSeek 主力"

    # 重启重新从磁盘加载后数据完整保留
    st2 = LLMProviderStore(str(pfile))
    assert st2.get_raw(created["id"])["api_key"] == "sk-secret-1234567890abcd"
    assert st2.delete(created["id"]) is True
    assert st2.get_defaults()["chat_provider_id"] == BUILTIN_MUSE_PROVIDER_ID


def test_prompt_studio_persistence_and_auto_resume(tmp_path):
    sfile = tmp_path / "prompt_studio.json"
    ps = PromptStudioStore(str(sfile))

    s1 = ps.create(title="", mode="video", canvas_id="cv_board_a", model="deepseek-chat")
    ps.append_message(s1["id"], "user", "帮我设计一段赛博东京雨夜 10 秒电影长镜头")
    ps.append_message(
        s1["id"],
        "assistant",
        "<<<PROMPT title=\"雨夜长镜头\" kind=\"video\" ratio=\"16:9\" duration=\"10\">>>\n低机位缓慢推进。\n<<<END_PROMPT>>>",
        prompt_cards=[{"title": "雨夜长镜头", "kind": "video", "aspect_ratio": "16:9", "duration": 10, "prompt": "低机位缓慢推进。"}],
    )
    ps.set_compaction(s1["id"], "已锁定赛博雨夜色调", 1, style_bible="主角：24岁黑长直风衣女性")

    s2 = ps.create(title="商业棚拍图", mode="image", canvas_id="cv_board_b", model="gpt-4o")
    ps.append_message(s2["id"], "user", "极简耳机商业棚拍")

    # 模拟服务重启，从磁盘重建实例
    ps_reloaded = PromptStudioStore(str(sfile))
    resumed_a = ps_reloaded.resume(canvas_id="cv_board_a")
    assert resumed_a["id"] == s1["id"]
    assert len(resumed_a["messages"]) == 2
    assert resumed_a["style_bible"] == "主角：24岁黑长直风衣女性"
    assert "赛博东京雨夜" in resumed_a["title"]

    resumed_b = ps_reloaded.resume(canvas_id="cv_board_b")
    assert resumed_b["id"] == s2["id"]

    # 截断重发
    first_mid = resumed_a["messages"][0]["id"]
    truncated = ps_reloaded.truncate_from(s1["id"], first_mid)
    assert truncated["messages"] == []


def test_director_card_extraction_and_optimizer_parsing():
    sample = """
这里先规划角色一致锁词，再拆两个连贯镜头：

<<<PROMPT title="镜头 1 · 雨夜回眸" kind="video" ratio="9:16" duration="8">>>
竖屏9:16中近景，24岁东亚黑长直女性身穿灰驼色风衣，缓慢推镜，霓虹倒影。
<<<END_PROMPT>>>

<<<PROMPT title="镜头 2 · 转身入人群" kind="video" ratio="9:16" duration="10">>>
延续上一镜头同款灰驼色风衣女性背影，跟拍融入暮色街头人群。
<<<END_PROMPT>>>
"""
    cards = extract_prompt_cards(sample, default_kind="video", default_ratio="16:9", default_duration=5)
    assert len(cards) == 2
    assert cards[0]["title"] == "镜头 1 · 雨夜回眸"
    assert cards[0]["aspect_ratio"] == "9:16"
    assert cards[0]["duration"] == 8
    assert cards[1]["duration"] == 10

    sys_p = build_director_system_prompt(
        mode="video",
        canvas_context={"kind": "video", "aspect_ratio": "9:16", "duration": 10, "has_ref": False},
        style_bible="固定红围巾",
        memory_summary="之前选定了35mm胶片风格",
    )
    assert "9:16" in sys_p
    assert "固定红围巾" in sys_p
    assert "35mm胶片风格" in sys_p

    raw_opt = '{"overall_score": 91, "dimensions": [{"name":"运镜","score":92,"comment":"稳"}], "issues": ["时长冲突"], "improvements": ["统一10秒"], "optimized_prompt": "最终无冲突电影级提示词"}'
    parsed = parse_optimize_response(raw_opt, "原词")
    assert parsed["overall_score"] == 91
    assert parsed["optimized_prompt"] == "最终无冲突电影级提示词"

    th, clean = _split_think_tags("<think>先分析镜头节奏</think>\n最终正文")
    assert th == "先分析镜头节奏"
    assert clean == "最终正文"
    assert mask_api_key("short") == "*****"


def test_muse_refusal_choice_parsing_and_conflict_resolver():
    reply_text = """先停在生成前——这份规格内部有冲突：
A: 按10秒等比压缩生成
B: 保留15.37秒编排，拆成两段生成
C: 保留15.37秒单段尝试生成
你选一个，我就按选定的时间轴改齐后生成。"""
    choices = MuseEngine._parse_choices_from_text(reply_text)
    assert len(choices) == 3
    assert choices[2] == "C: 保留15.37秒单段尝试生成"

    err = MuseModelRefusalError(
        "模型未生成媒体",
        full_text=reply_text,
        choices=choices,
        thread_url="https://muse.ai/thread/abc123",
        account_id="acc_1",
    )
    assert err.thread_url == "https://muse.ai/thread/abc123"
    assert err.account_id == "acc_1"
    assert len(err.choices) == 3

    sys_p, msgs = build_muse_conflict_resolver_messages(
        original_prompt="15.37秒写实视频",
        muse_reply=reply_text,
        choices=choices,
        kind="video",
        aspect_ratio="16:9",
        duration=10,
    )
    assert "selected_choice" in sys_p
    assert "C: 保留15.37秒单段尝试生成" in msgs[0]["content"]
