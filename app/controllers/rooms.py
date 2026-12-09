"""Room directory of the housing project, grouped by floor.

The rooms themselves come from `floor_config` on the bot-config page, the
groups using a room name it in a "**Räume:**" section on their page, and the
residents of a Top come from the address stored on the Nextcloud users.
"""

from ravyn import Request, Template, get

from app.i18n import activate, template_context
from app.services.rooms import floor_rows


@get("/rooms")
def rooms_page(request: Request) -> Template:
    activate(request)
    return Template(
        name="rooms.html",
        context=template_context(request, floors=floor_rows()),
    )
