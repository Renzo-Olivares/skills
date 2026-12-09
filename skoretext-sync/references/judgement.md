# Judgement rules

The script stops for you in two situations: a cherry-pick conflict and a failed check. These rules say what you may resolve yourself. When a case is not covered, treat it as not yours.

## Conflicts

A conflict is **mechanical** when both sides can be kept in full and, after your resolution, each side's code behaves exactly as it did on its own side: upstream's code as it does upstream, the commit's code as it does in the commit. You never choose which behaviour wins. Resolve these yourself:

- Both sides inserted different lines at the same place, and the insertions do not depend on each other. Keep both, in the order that matches the surrounding code.
- Both sides inserted at the same place and one insertion is a self-contained branch that returns early for a case the other side does not handle (for example a branch taken only by a new opt-in code path). Put that branch first, so its case leaves exactly as the commit wrote it and every other case reaches the other side's code unchanged. Say in the report that the two insertions were ordered this way.
- One side moved or reformatted code that the other side added lines next to. Keep the new layout and re-add the lines.
- Comment-only differences. Prefer the wording of the newer side.
- Both sides appended to the same list, such as source lists, build arguments, imports or test registrations. Keep every entry and follow the list's existing ordering.
- The chain's commit adds a declaration beside one that upstream reworded or re-typed. Keep upstream's form of the existing declaration and add the new one.
- The commit's side of the conflict repeats old context lines (a comment or declaration from an older version of the code below it) that the other side has since replaced. Keep the replacement and add only the lines the commit itself adds; `git log -1 -p CHERRY_PICK_HEAD -- <file>` shows which those are.

A conflict is **not mechanical** when any of these holds. Do not resolve it:

- The two sides change the same statement or expression in different ways.
- Upstream removed or renamed something the commit calls, so the commit's code would need rewriting to compile.
- Keeping both sides would run the same logic twice, or would make one side's change unreachable.
- You would have to drop lines that either side itself added.
- You cannot tell what one side intended.

After resolving, check that no conflict markers remain and that the file still reads as coherent code around the resolved region. Record, for the report, the file and one sentence on what you kept.

## Failed checks

A rebase can apply cleanly and still break, for example when upstream changes a constructor that the branch's tests call. Fix these yourself:

- Formatting reported by `dart format`.
- Analysis errors or test failures inside code that the branch's own commits add, where the fix adapts that code to an upstream API change and the test still asserts the same behaviour. Typical cases are a renamed parameter, a new required argument or a changed way of constructing a test fixture.

Do not fix these:

- Anything that requires changing what the feature code does at run time.
- Anything that requires editing code the branch's commits did not add. That includes code added by a commit of the branch underneath: a fixup made while one branch is waiting can only be folded into that branch's own commits.
- A test that now fails because the behaviour it asserts changed upstream. That is a decision for the user.
- A missing Skia build-file name. The script blocks the branch itself.
- A failure caused by the environment, such as a toolchain download that fails. Report it; do not work around it.

Commit each fix with `git commit --fixup=<commit>`, naming the commit on the branch that added the code you changed. `git log --oneline <base>..HEAD -- <file>` shows which commit that is.
