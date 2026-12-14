// Directory uploads are read as bounded UTF-8 text only. Never execute scripts or follow links.
export async function directoryPackage(ctx, entries) {
  const members = Array.from(entries);
  if (!members.length) throw Error("所选目录中没有文件。");
  if (
    members.length > 17 ||
    members.reduce((sum, item) => sum + item.size, 0) > 1048576
  )
    throw Error("目录最多包含一个 SKILL.md 和 16 份资料，合计不超过 1 MiB。");
  const files = Object.create(null);
  const decoder = new TextDecoder("utf-8", { fatal: true });
  const root = members[0].webkitRelativePath.split("/")[0];
  let source = "";
  for (const file of members) {
    const [folder, ...rest] = file.webkitRelativePath.split("/");
    const path = rest.join("/");
    if (folder !== root || !path) throw Error("请选择一个 Skill 目录。");
    if (
      path !== "SKILL.md" &&
      !/^(?:references|assets|templates)\/.+\.(?:txt|md|json|csv|yaml|yml)$/i.test(
        path,
      )
    )
      throw Error(
        "检测到不支持的文件 " +
          path +
          "。请选择仅含 SKILL.md 和文本资料的目录。",
      );
    let value;
    try {
      value = decoder.decode(await file.arrayBuffer());
    } catch {
      throw Error("无法读取 " + path + "，请确认其编码为 UTF-8。");
    }
    if (path === "SKILL.md") source = value;
    else files[path] = value;
  }
  if (!source.trim()) throw Error("目录根部需要一份 SKILL.md。");
  const result = await ctx.request("/api/skills/validate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ source, files }),
  });
  if (result.name !== root)
    throw Error(
      "目录名需与 SKILL.md 的 name 一致。也可单独导入文件后调整标识。",
    );
  return result;
}
