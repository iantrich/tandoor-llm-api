"""Skills, served through the real Home Assistant API and MCP rendering."""
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock

import probatio
import pytest
from homeassistant.components.mcp_server.server import _format_tool
from homeassistant.helpers import llm

sys.path.insert(0, str(Path(__file__).parents[1]))
from custom_components.tandoor_llm import llm_api  # noqa: E402
from custom_components.tandoor_llm.skill_loader import SKILLS_DIR, load_skills  # noqa: E402
from custom_components.tandoor_llm.tandoor_client import TandoorClient  # noqa: E402

TOOL_NAMES = {t.name.removeprefix("tandoor_llm__") for t in llm_api.TOOLS}


async def get_tools(house_rules=""):
    """The tools exactly as the registered API offers them."""
    api = llm_api.TandoorLLMAPI(
        hass=MagicMock(), id="tandoor_llm", name="Tandoor",
        client=MagicMock(spec_set=TandoorClient),
        skills=load_skills(), house_rules=house_rules,
    )
    instance = await api.async_get_api_instance(MagicMock())
    return {t.name: t for t in instance.tools}


async def read(name, house_rules=""):
    tool = (await get_tools(house_rules))["tandoor_llm__get_skill"]
    args = tool.parameters({"name": name})
    return (await tool.async_call(None, llm.ToolInput(tool_name=tool.name, tool_args=args), None)).data


def test_every_file_is_a_skill_named_after_itself():
    skills = load_skills()
    assert set(skills) == {p.stem for p in SKILLS_DIR.glob("*.md")}
    assert set(skills) == {"recipe-style", "library-cleanup", "aisles"}
    for skill in skills.values():
        assert skill.description and skill.content.startswith("# ")


def test_skills_only_mention_tools_that_exist():
    """A renamed tool must not leave a skill pointing at nothing."""
    not_tools = {"dry_run", "working_time", "waiting_time", "servings_text"}
    for skill in load_skills().values():
        for name in re.findall(r"`([a-z]+(?:_[a-z]+)+)`", skill.content):
            assert name in TOOL_NAMES | not_tools, f"{skill.name}: {name}"


@pytest.mark.asyncio
async def test_the_client_sees_every_skill_in_the_tool():
    tool = (await get_tools())["tandoor_llm__get_skill"]
    # By alias, because the attribute names differ between mcp 1.x and 2.x.
    spec = _format_tool(tool, None).model_dump(by_alias=True)
    assert spec["inputSchema"]["properties"]["name"]["enum"] == list(load_skills())
    assert spec["inputSchema"]["required"] == ["name"]
    assert spec["annotations"]["readOnlyHint"] is True
    for skill in load_skills().values():
        assert skill.description in spec["description"]


@pytest.mark.asyncio
async def test_tools_point_to_a_real_skill():
    tools = await get_tools()
    for name, skill in llm_api.SKILL_FOR_TOOL.items():
        assert skill in load_skills()
        assert f"get_skill '{skill}'" in tools[f"tandoor_llm__{name}"].description


@pytest.mark.asyncio
async def test_house_rules_come_with_every_skill():
    for name in load_skills():
        assert (await read(name, " Aisle 6: frozen\n"))["house_rules"] == "Aisle 6: frozen"
    assert "house_rules" not in await read("aisles", "  ")


@pytest.mark.asyncio
async def test_unknown_skill_is_rejected():
    with pytest.raises(probatio.Invalid):
        await read("nope")
