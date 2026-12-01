"""The prebuilt Tailwind stylesheet (app/static/tw.css) covers every Tailwind class the app uses.

Pages used to load the Tailwind Play CDN, which built CSS in the browser from whatever classes
were on the page. Now tw.css is built ahead of time by scripts/build_css.sh. If someone adds a
class like "md:grid-cols-3" to a template and forgets to rebuild, the class silently does
nothing; this test catches that. Fix: run scripts/build_css.sh and commit app/static/tw.css.
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
TEMPLATES = APP / "templates"
STATIC = APP / "static"
TW_CSS = STATIC / "tw.css"

# Classes whose names are put together at runtime, so neither the build nor this scan can see
# them whole in the source. Keep in step with `safelist` in tailwind.config.js.
SAFELIST: set[str] = set()

# Tokens that look like Tailwind but are not meant to be (dead or third-party class names).
NOT_TAILWIND = {
    "h-sales", "h-po", "h-here-form",  # dashboard hooks (h-card family), no CSS of their own
    "ml-main",  # mail thread column hook
}

# Roughly: the names Tailwind v3 utilities start with. Only used to decide which class tokens to
# check, so custom classes like "card" or "btn-primary" are left alone.
UTILITY = re.compile(r"""^(?:
    (?:text|bg|border|ring|outline|divide|fill|stroke|from|via|to|decoration|placeholder|accent|caret
      |shadow|rounded|font|leading|tracking|whitespace|break|overflow|object|opacity|z|order|cursor
      |select|pointer-events|transition|duration|ease|delay|rotate|scale|translate|skew|origin|gap
      |space|items|justify|content|self|place|align|grid-cols|grid-rows|col|row|auto-cols|auto-rows
      |basis|grow|shrink|flex|top|right|bottom|left|inset|start|end|w|h|min-w|min-h|max-w|max-h|size
      |p|px|py|pt|pr|pb|pl|ps|pe|m|mx|my|mt|mr|mb|ml|ms|me|list|line-clamp|columns|aspect|backdrop
      |blur|brightness|contrast|grayscale|invert|saturate|sepia|drop-shadow|mix-blend|bg-blend
      |indent|underline-offset|scroll|snap|touch|will-change|appearance|resize|table|float|clear
      |box|isolation|overscroll|visible|invisible|collapse|tabular|antialiased|subpixel)(?:-.*)?
  | block|inline|inline-block|inline-flex|inline-grid|flex|grid|contents|hidden|static|fixed|absolute
  | relative|sticky|container|truncate|uppercase|lowercase|capitalize|normal-case|italic|not-italic
  | underline|overline|line-through|no-underline|sr-only|not-sr-only|transform|filter|shadow|rounded
  | border|ring|outline|grow|shrink|isolate|invisible|visible|antialiased|ordinal|slashed-zero
  | lining-nums|oldstyle-nums|proportional-nums|tabular-nums|diagonal-fractions|stacked-fractions
)$""", re.X)

CLASS_ATTR = re.compile(r"""\bclass(?:Name)?\s*=\s*(?:"([^"]*)"|'([^']*)')""")
JS_CLASS_CALL = re.compile(r"""classList\.(?:add|remove|toggle)\(\s*(['"])([^'"]+)\1""")
JINJA_STMT = re.compile(r"\{%.*?%\}", re.S)
JINJA_EXPR = re.compile(r"\{\{(.*?)\}\}", re.S)
JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.S)
STRING_LITERAL = re.compile(r"'([^']*)'|\"([^\"]*)\"")
STYLE_BLOCK = re.compile(r"<style[^>]*>(.*?)</style>", re.S | re.I)
CSS_CLASS = re.compile(r"\.((?:\\.|[A-Za-z0-9_-])+)")


def _unescape(name: str) -> str:
    return re.sub(r"\\(.)", r"\1", name)


def css_classes(css: str) -> set[str]:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    css = re.sub(r"url\([^)]*\)", "", css)
    names = set()
    for prelude in re.findall(r"([^{};]+)\{", css):  # selectors (and @media lines), not declarations
        names.update(_unescape(m) for m in CSS_CLASS.findall(prelude))
    return names


def source_files():
    yield from sorted(TEMPLATES.rglob("*.html"))
    yield from sorted(p for p in STATIC.rglob("*.js") if "vendor" not in p.relative_to(STATIC).parts)
    yield from sorted(APP.rglob("*.py"))


def own_css_classes() -> set[str]:
    """Class names the app styles itself (imperial*.css, <style> blocks): not Tailwind's."""
    names = set()
    for css in STATIC.rglob("*.css"):
        if css != TW_CSS:
            names |= css_classes(css.read_text(encoding="utf-8"))
    for path in source_files():
        for block in STYLE_BLOCK.findall(path.read_text(encoding="utf-8")):
            names |= css_classes(JINJA_EXPR.sub(" ", JINJA_STMT.sub(" ", block)))
    return names


def class_tokens(text: str) -> set[str]:
    """Whole class names in class="..." attributes and classList calls.

    Jinja statements ({% if %}) are dropped and the text around them kept; a token glued to a
    {{ expression }} (like "pill-{{ status }}") is built at runtime and skipped, but string
    literals inside the expression ({{ 'text-red-400' if late }}) are checked.
    """
    tokens = set()
    text = JINJA_COMMENT.sub(" ", text)
    values = [a or b for a, b in CLASS_ATTR.findall(text)] + [m[1] for m in JS_CLASS_CALL.findall(text)]
    for value in values:
        value = JINJA_STMT.sub(" ", value)
        for expr in JINJA_EXPR.findall(value):
            for m in STRING_LITERAL.finditer(expr):
                if not expr[m.end():].lstrip().startswith(":"):  # dict keys aren't class names
                    tokens.update((m.group(1) or m.group(2) or "").split())
        value = JINJA_EXPR.sub("\0", value)
        tokens.update(t for t in value.split() if not re.search(r"[\0{}$+()\\<>=;,'\"`]", t))
    return tokens


def utility_part(token: str) -> str:
    """'md:hover:-mt-2' -> 'mt-2'; '!text-sm' -> 'text-sm'."""
    parts, depth, cur = [], 0, ""
    for ch in token:
        depth += ch == "["
        depth -= ch == "]"
        if ch == ":" and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    return cur.lstrip("!").lstrip("-")


def looks_like_tailwind(token: str) -> bool:
    return bool(token) and bool(UTILITY.match(utility_part(token)))


class TailwindBuild(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.css = TW_CSS.read_text(encoding="utf-8")
        cls.built = css_classes(cls.css)

    def test_every_tailwind_class_in_use_is_built(self):
        own = own_css_classes()
        missing = {}
        for path in source_files():
            for token in class_tokens(path.read_text(encoding="utf-8")):
                if token in own or token in NOT_TAILWIND or not looks_like_tailwind(token):
                    continue
                if token not in self.built:
                    missing.setdefault(token, str(path.relative_to(ROOT)))
        self.assertFalse(missing, "Tailwind classes not in app/static/tw.css; run scripts/build_css.sh "
                                  "and commit tw.css: " + ", ".join(f"{t} ({p})" for t, p in sorted(missing.items())))

    def test_safelist_matches_config_and_is_built(self):
        config = (ROOT / "tailwind.config.js").read_text(encoding="utf-8")
        listed = set(re.findall(r"['\"]([^'\"]+)['\"]", re.search(r"safelist:\s*\[(.*?)\]", config, re.S).group(1)))
        self.assertEqual(listed, SAFELIST)
        self.assertFalse(SAFELIST - self.built)

    def test_brand_colors_and_preflight(self):
        for name, rgb in (("text-gold-300", "140 116 52"), ("bg-plum-900", "22 17 28")):  # #8C7434, #16111C
            self.assertIn(name, self.built)
            self.assertRegex(self.css, r"\." + name + r"\{[^}]*rgb\(" + rgb)
        self.assertRegex(self.css, r"box-sizing:border-box")  # preflight is on, like the CDN
        self.assertNotIn("\n\n", self.css)  # minified

    def test_scanner_sees_the_shapes_templates_use(self):
        html = """<p class="a text-sm {% if x %}text-red-400{% else %}md:flex{% endif %} pill-{{ s }}
                  {{ 'font-bold' if y }} {{ {'text':'border-sky-500'}[k] }}"></p>
                  <script>el.classList.add('hidden')</script>"""
        self.assertEqual(class_tokens(html), {"a", "text-sm", "text-red-400", "md:flex", "font-bold",
                                                "border-sky-500", "hidden"})
        self.assertTrue(looks_like_tailwind("md:hover:-mt-2"))
        self.assertTrue(looks_like_tailwind("w-[120px]"))
        self.assertFalse(looks_like_tailwind("btn-primary"))
        self.assertFalse(looks_like_tailwind("card"))

    def test_no_page_loads_the_cdn_or_unpkg(self):
        for path in TEMPLATES.rglob("*.html"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("cdn.tailwindcss.com", text, path)
            self.assertNotIn("tailwind.config", text, path)
            self.assertNotIn("unpkg.com", text, path)
        base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
        self.assertIn("/static/tw.css?v={{ static_v('tw.css') }}", base)
        self.assertIn("/static/vendor/htmx.min.js?v=", base)

    def test_vendored_htmx_is_1_9_10(self):
        self.assertIn('version:"1.9.10"', (STATIC / "vendor" / "htmx.min.js").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
