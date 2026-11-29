from fastapi.templating import Jinja2Templates

# Cache-bust token for /static asset URLs (?v={{ asset_v }}). Bump on deploys
# so browsers fetch fresh JS/CSS even if an old response was cached hard.
ASSET_VERSION = "20261128b"


def make_templates() -> Jinja2Templates:
    """Single factory for Jinja2Templates instances.

    Guarantees the `asset_v` global exists everywhere base.html is rendered —
    previously admin.py/auth.py built bare instances and cache-busting
    silently rendered empty on their pages.
    """
    templates = Jinja2Templates(directory="app/templates")
    templates.env.globals["asset_v"] = ASSET_VERSION
    return templates
