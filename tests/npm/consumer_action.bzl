"""Exercise the public npm_tool_tree recipe from a consumer-defined action."""

load("@curlewlabs_rules_archive_store//archive_store:archives.bzl", "archive_tree_attrs")
load("//npm:defs.bzl", "NpmLinkInfo", "NpmPackagesInfo", "npm_tool_tree")

_BUN = Label("//tests/npm:bun")
_PROBE = """
import { stat } from "node:fs/promises";
import { createRequire } from "node:module";
import { resolve } from "node:path";
const root = resolve(process.env.TREE);
if (!(await stat(resolve(root, "node_modules/.bin/semver"))).isFile()) {
  throw new Error("semver bin is not a file under the returned workspace root");
}
const load = createRequire(resolve(root, "probe.cjs"));
if (!load("semver").satisfies("1.2.3", ">=1")) {
  throw new Error("could not use semver from the action's linked tree");
}
await Bun.write(process.env.MARKER, "semver");
"""

def _consumer_action_impl(ctx):
    bun = ctx.attr._bun[DefaultInfo].files_to_run
    tree = npm_tool_tree(ctx, "npm", ctx.attr.links, bun)
    marker = ctx.actions.declare_file(ctx.label.name + ".passed")
    ctx.actions.run(
        executable = tree.executable,
        arguments = tree.arguments + ["--no-install", "-e", _PROBE],
        inputs = tree.inputs,
        tools = tree.tools,
        env = {
            "MARKER": marker.path,
            "TREE": tree.path,
        },
        outputs = [marker],
    )
    return [DefaultInfo(files = depset([marker]))]

consumer_action_probe = rule(
    implementation = _consumer_action_impl,
    attrs = {
        "links": attr.label_list(cfg = "exec", providers = [NpmLinkInfo, NpmPackagesInfo]),
        "_bun": attr.label(cfg = "exec", executable = True, default = _BUN),
    } | archive_tree_attrs(_BUN),
)
