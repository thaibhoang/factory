import { fireEvent, render, screen, within } from "@testing-library/react"
import { expect, test, vi } from "vitest"
import type { ReviewFile } from "@/lib/api"
import { ReviewFiles } from "./ReviewFiles"

// the real plugin, except for a text that stands for one the renderer cannot handle
vi.mock("remark-gfm", async (original) => {
  const real = (await original<typeof import("remark-gfm")>()).default
  return {
    default: function (this: ThisParameterType<typeof real>) {
      real.call(this)
      return (_tree: unknown, file: { value: unknown }) => {
        if (String(file.value).includes("BREAK-THE-RENDERER")) throw new RangeError("too deep")
      }
    },
  }
})

function show(text: string | null, path = "docs/spec.md", reason: string | null = null) {
  return render(<ReviewFiles review={{ files: [{ path, text, reason }], error: null }} />)
}

test("every file has a heading with its path, and the listing error is shown", () => {
  const files: ReviewFile[] = [
    { path: "docs/a.md", text: "# Title\n\n- one", reason: null },
    { path: "docs/b.txt", text: "# not a title", reason: null },
  ]
  render(<ReviewFiles review={{ files, error: "cannot list" }} />)
  const section = within(screen.getByRole("region", { name: "Tệp cần duyệt" }))
  expect(section.getByRole("heading", { name: "docs/a.md" })).toBeDefined()
  expect(section.getByRole("heading", { name: "docs/b.txt" })).toBeDefined()
  expect(section.getByRole("heading", { name: "Title", level: 4 })).toBeDefined()
  expect(section.getByRole("listitem").textContent).toBe("one")
  expect(section.getByText("# not a title")).toBeDefined()
  expect(section.getByText("cannot list")).toBeDefined()
  expect(section.getAllByRole("button")).toHaveLength(1)
})

test.each([
  ["outside", "Tệp nằm ngoài thư mục làm việc"],
  ["missing", "Không tìm thấy tệp"],
  ["not_a_file", "Không phải là tệp đọc được"],
  ["not_text", "Không phải tệp văn bản"],
  ["too_large", "Tệp quá lớn"],
])("a file without text says why: %s", (reason, label) => {
  show(null, "docs/spec.md", reason)
  expect(screen.getByText(label)).toBeDefined()
  expect(screen.queryByRole("button")).toBeNull()
})

test("the source of a Markdown file can be seen, with what rendering hides", () => {
  const text = '<!-- hidden -->\n\n[x]: http://ref.example "title"'
  const { container } = show(text)
  fireEvent.click(screen.getByRole("button", { name: "Xem mã nguồn" }))
  expect(container.textContent).toContain(text)
  fireEvent.click(screen.getByRole("button", { name: "Xem bản định dạng" }))
  expect(container.textContent).not.toContain("ref.example")
})

test("raw HTML is text and images are not loaded", () => {
  const { container } = show(
    '<script>alert(1)</script>\n\n<img src=x onerror="alert(2)">\n\n![a cat](https://example.com/c.png) ![](data:image/png;base64,AA)',
  )
  expect(container.querySelector("script, img, [onerror]")).toBeNull()
  expect(container.textContent).toContain("<script>alert(1)</script>")
  expect(container.textContent).toContain('<img src=x onerror="alert(2)">')
  expect(container.textContent).toContain("[Hình: a cat — https://example.com/c.png]")
  expect(container.textContent).toContain("[Hình: không có mô tả — data:image/png;base64,AA]")
})

test.each([
  ["http://example.com/a", "http://example.com/a"],
  ["HTTPS://Example.com", "https://example.com/"],
  ["MailTo:a@example.com", "mailto:a@example.com"],
  ["https://аpple.com", "https://xn--pple-43d.com/"],
])("%s is a link that shows its target", (address, target) => {
  const { container } = show(`[go](${address})`)
  const link = screen.getByRole("link", { name: "go" })
  expect(link.getAttribute("href")).toBe(target)
  expect(link.getAttribute("target")).toBe("_blank")
  expect(link.getAttribute("rel")).toBe("noopener noreferrer")
  expect(container.textContent).toContain(`go (${target})`)
})

test.each([
  "javascript:alert(1)",
  "JavaScript:alert(1)",
  "data:text/html,x",
  "/api/session",
  "//example.com",
  "http:foo",
  "#/new",
  "ftp://example.com",
  "http://",
])("%s is not a link", (address) => {
  const { container } = show(`[go](${address})`)
  expect(container.querySelector("a, [href]")).toBeNull()
  expect(container.textContent).toContain(`go (${address})`)
})

test("tables keep their alignment without a style attribute, and footnotes are text in Vietnamese", () => {
  const { container } = show("| a | b |\n|:-:|--:|\n| 1 | 2 |\n\n- [x] done\n\nsee[^1]\n\n[^1]: note")
  expect(screen.getByRole("columnheader", { name: "a" }).className).toContain("text-center")
  expect(screen.getByRole("cell", { name: "2" }).className).toContain("text-right")
  expect(container.querySelector("[style], [node], a, input")).toBeNull()
  expect(screen.getByRole("img", { name: "Đã xong" })).toBeDefined()
  expect(screen.getByRole("heading", { name: "Chú thích" }).className).toContain("sr-only")
  expect(container.textContent).not.toContain("user-content")
})

test("a file over 200 kB opens as source", () => {
  show(`# Big\n\n${"ă".repeat(100_001)}`)
  expect(screen.queryByRole("heading", { name: "Big" })).toBeNull()
  expect(screen.getByRole("button", { name: "Xem bản định dạng" })).toBeDefined()
})

test("a file that cannot be rendered falls back to its source", () => {
  vi.spyOn(console, "error").mockImplementation(() => {})
  const { container } = show("# BREAK-THE-RENDERER")
  expect(screen.getByRole("heading", { name: "docs/spec.md" })).toBeDefined()
  expect(container.textContent).toContain("# BREAK-THE-RENDERER")
})

test("autolinks, reference links and images inside links pass the same gate", () => {
  const { container } = show(
    "[ref][x] <javascript:alert(2)> www.example.com\n\n[![pic](javascript:alert(3))](http://e.com)\n\n[x]: javascript:alert(1)",
  )
  expect(screen.getAllByRole("link").map((link) => link.getAttribute("href"))).toEqual([
    "http://www.example.com/",
    "http://e.com/",
  ])
  expect(container.querySelector("img")).toBeNull()
  expect(container.textContent).toContain("ref (javascript:alert(1))")
  expect(container.textContent).toContain("[Hình: pic — javascript:alert(3)]")
})
