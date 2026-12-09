"""Room directory of the housing project, grouped by floor.

The rooms themselves come from `floor_config` on the bot-config page, the
groups using a room name it in a "**Räume:**" section on their page, and the
residents of a Top come from the address stored on the Nextcloud users.
"""

from ravyn import Request, Template, get

from app.i18n import activate, template_context
from app.services.config import bot_config
from app.services.rooms import floor_rows


@get("/rooms")
def rooms_page(
    request: Request,
    filtered: str = "",
    shared: str = "",
    private: str = "",
) -> Template:
    activate(request)
    # Both kinds are shown by default. The form's `filtered` marker tells this
    # default apart from "both boxes unchecked"; without it, an empty query
    # string (a plain /rooms link) keeps every room visible.
    show_shared = bool(shared) if filtered else True
    show_private = bool(private) if filtered else True
    return Template(
        name="rooms.html",
        context=template_context(
            request,
            floors=floor_rows(include_shared=show_shared, include_private=show_private),
            show_shared=show_shared,
            show_private=show_private,
            has_floor_config=bool(bot_config.floor_config),
        ),
    )
