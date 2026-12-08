"""Jinja2 templates that accept both the old call style, TemplateResponse(name, context),
and the current one, TemplateResponse(request, name, context). Lets the app run on current,
patched Starlette without rewriting every route at once."""
from datetime import datetime, timezone

from fastapi.templating import Jinja2Templates as _Base


def shop_time(value):
    """A saved time (naive values are UTC) as Phoenix time, so 7 PM tonight doesn't read as tomorrow."""
    if not isinstance(value, datetime):
        return value
    from app.appointments import PHOENIX
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(PHOENIX)


def doc_title(filename) -> str:
    """A shared file's name as a customer reads it: no extension, underscores as spaces."""
    stem = str(filename or "Document").rsplit(".", 1)[0] if "." in str(filename or "") else str(filename or "Document")
    return " ".join(stem.replace("_", " ").split()) or "Document"


def _car_here(ro) -> bool:
    from app import shop_board
    return shop_board.car_here(ro)


def shop_name(user) -> str | None:
    """Another shop's own name for the menu and page titles; None for Imperial."""
    from app import permissions
    if not permissions.other_shop(user):
        return None
    from app.database import SessionLocal
    from app.shop_model import Shop
    db = SessionLocal()
    try:
        shop = db.get(Shop, user.shop_id)
        return (shop.name if shop else None) or "Your shop"
    except Exception:  # noqa: BLE001 - a menu label never breaks a page
        return "Your shop"
    finally:
        db.close()


class Jinja2Templates(_Base):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from app import public_links
        self.env.globals["public_base"] = public_links.base_url  # customer links: imperialautophx.com
        self.env.filters["shop_time"] = shop_time
        self.env.filters["doc_title"] = doc_title
        from app import discounts
        self.env.filters["money"] = discounts.money  # -$75.00 for a discount, never $-75.00
        self.env.globals["car_here"] = _car_here  # the job's car is at the shop, as the TV board counts it
        from app import uhaul
        self.env.globals["uhaul_on"] = uhaul.enabled  # the U-Haul page shows in the menu once switched on
        from app import mail_model
        from app import notifications
        self.env.globals["bell_count"] = notifications.bell_count  # the number on the top bar's bell
        from app import owner_questions
        self.env.globals["owner_name"] = owner_questions.owner_first_name  # "Ask Jae" on a job or customer file
        self.env.globals["mail_enabled"] = mail_model.enabled  # Email in the sidebar once its tables exist
        from app import permissions
        self.env.globals["other_shop"] = permissions.other_shop  # another shop's login: hide Imperial-only pages
        self.env.globals["shop_name"] = shop_name  # the signed-in shop's own name, for another shop
        from app import staff_guide
        self.env.globals["guide_state"] = staff_guide.page_state  # Julie's guided tips: office logins only
        self.env.globals["guide_lessons"] = staff_guide.lessons_json
        from app import dev_section
        self.env.globals["dev_section_enabled"] = dev_section.enabled  # one Developer link, owner only
        self.env.globals["is_dev_path"] = dev_section.is_dev_path
        from app.static_assets import static_v
        self.env.globals["static_v"] = static_v  # /static/x.css?v={{ static_v('x.css') }}: cached until x.css changes

    def TemplateResponse(self, *args, **kwargs):  # noqa: N802 - Starlette's name
        if args and isinstance(args[0], str):
            name, rest = args[0], args[1:]
            context = rest[0] if rest else kwargs.pop("context", {})
            request = (context or {}).get("request") or kwargs.pop("request", None)
            return super().TemplateResponse(request, name, context, *rest[1:], **kwargs)
        return super().TemplateResponse(*args, **kwargs)
