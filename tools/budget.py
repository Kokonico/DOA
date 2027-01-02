"""Her budget, and spending more of it on a hard question."""

import budget
from tools import ToolContext, tool


@tool
def check_budget() -> dict:
    """Check your own budget: how much money you've spent thinking and searching today, what's left, and when it resets."""
    return budget.summary()


@tool(where="both")
async def think_harder(ctx: ToolContext) -> str:
    """Switch to your smartest model for the rest of this reply. Call it first when something really needs it: tricky
    reasoning or maths, debugging code, a delicate situation, a long job with many steps. It costs several times more, so
    not for chatting, looking things up, or simple questions."""
    if ctx.tier == "high":
        return "You already are on your smartest model."
    if not budget.can_afford("reply"):
        return "There isn't enough budget left for that today, do your best as you are."
    ctx.tier = "high"
    return "Done, you're on your smartest model now. Carry on."
