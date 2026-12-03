import html2text

BASE = "https://manual.invalid/work/"


def conv(html_snippet, links_each_paragraph=False, body_width=0):
    h = html2text.HTML2Text(baseurl=BASE, bodywidth=body_width)
    h.inline_links = False          # reference-style links
    h.use_automatic_links = False   # auto links off in initial sample
    h.wrap_links = False            # wrapping off in initial sample
    h.links_each_paragraph = links_each_paragraph
    return h.handle(html_snippet)


print("=== 1. A alone cheapest href 'help' ===")
print(conv('<a href="help" title="Guide">A</a>'))

print("=== 2. B alone cheapest absolute ===")
print(conv('<a href="https://manual.invalid/work/help" title="Guide">B</a>'))

print("=== 3. merged each picks own cheapest (different literals) ===")
merged_cheap = (
    '<a href="help" title="Guide">A</a>'
    '<a href="https://manual.invalid/work/help" title="Guide">B</a>'
)
print(conv(merged_cheap))

print("=== 4. merged both ./help ===")
merged_shared = (
    '<a href="./help" title="Guide">A</a>'
    '<a href="./help" title="Guide">B</a>'
)
print(conv(merged_shared))

print("=== 5. shared ./help + C same url title Log ===")
with_c = (
    '<a href="./help" title="Guide">A</a>'
    '<a href="./help" title="Guide">B</a>'
    '<a href="./help" title="Log">C</a>'
)
print(conv(with_c))

print("=== 6. LEP True: A, flush para, B same href+title ===")
flushed = (
    '<p><a href="./help" title="Guide">A</a></p>'
    '<p>ordinary body text that forces the footnote to be emitted</p>'
    '<p><a href="./help" title="Guide">B</a></p>'
)
print(conv(flushed, links_each_paragraph=True))

print("=== 7. LEP False control ===")
print(conv(flushed, links_each_paragraph=False))
