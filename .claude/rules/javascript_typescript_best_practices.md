---
description: JavaScript coding standards for the OPUS web front end in src/opus_app/static/js/ — plain browser JavaScript with jQuery, no build step, typed with JSDoc for TypeScript's checkJs mode.
paths:
  - "src/opus_app/static/js/**"
  - "src/opus_app/apps/*/templates/**"
---

# JavaScript Best Practices

Apply these rules to ALL new and modified JavaScript in the OPUS front end.

## 1. What This Code Is

- **Where it lives.** The project's own JavaScript is `src/opus_app/static/js/`.
  `src/opus_app/static/js/README.md` describes each script and the namespace
  object it defines.
- **How it ships.** It is plain browser JavaScript with **no build step**: the
  files in the tree are the files the browser runs. Django serves them from the
  static tree, `ui/base.html` loads them with `<script>` tags (with
  `{{ VERSION_SUFFIX }}` appended for cache busting), and they ship in the wheel
  as package data, because a deployed server collects its static files from the
  installed package. A change to a script is live once the server has collected
  it; there is nothing to compile, bundle or minify.
- **Vendored code is not ours.** These paths under `src/opus_app/static/` are
  third-party copies: `admin/`, `cdn_fallback/`, `coreui/`, `perfect-scrollbar/`
  and `css/normalize.css`. NEVER edit them, lint them, or apply these rules to
  them. Upgrade one by replacing it with the upstream release.
- **The feedback widget is shared with rms-website.** `feedback/` is a copy of
  rms-website's `website/feedback/`: `feedback.html` and `css/feedback.css` are
  identical to it, and `js/feedback.js` differs only in how it finds
  `feedback.html`, since rms-website's copy is a Jekyll template. Make a change
  in rms-website first and copy it across, so the two stay the same.
- **jQuery stays.** The front end is built on jQuery, which `ui/base.html` loads
  (with a local fallback) before the project's scripts, and it is not a removal
  target. Use it where the surrounding code does, consistently, rather than
  mixing in a second way of doing the same DOM work in one function.

## 2. Direction for New and Restructured Code

When a change restructures a script rather than patching it, move it this way;
do not undertake the move as a side effect of an unrelated fix.

- **Native ES modules, no build step.** A script becomes a module loaded with
  `<script type="module">`, exporting named functions instead of attaching them
  to a global namespace object, and importing what it needs by relative path.
  Modules run in the browser as written, so this keeps the no-build property.
- **TypeScript checking through JSDoc, in `.js` files.** Types are written as
  JSDoc annotations (`@param`, `@returns`, `@typedef`, `@type`) for the
  TypeScript compiler's `checkJs` mode. No JavaScript check runs in
  `scripts/run-all-checks.sh` or CI yet, so the annotations document intent until
  that check is added. The source stays `.js`; do not introduce `.ts` files, which
  would need a compile step to ship.
- **Shared state is explicit.** A value several scripts use is exported by one
  module and imported by the others, rather than read off a global.

## 3. Naming and Style

- **Functions and variables**: `camelCase`. `SCREAMING_SNAKE_CASE` only for true
  constants, such as the `DEFAULT_*` values `ui/header.html` defines from
  `settings.py`.
- **Classes and JSDoc typedefs**: `PascalCase`.
- **Boolean variables**: `is`, `has`, `should`, `can` (e.g. `isLoading`).
- **Event handlers**: prefix with `handle` (e.g. `handleClick`) for new code.
- **Maximum line length**: prefer 100 characters. Break long lines at logical
  points.
- **Falsy checks**: Be explicit. Use `x === null` or `x === undefined` (or
  `x == null` for both) when that is the intent; do not rely on truthiness when
  `0`, `""` or `false` are valid values. Prefer `?.` and `??` over long
  conditional chains where they read more clearly.
- **Declarations**: `const` by default, `let` only when reassigning, never
  `var` in new code. Avoid mutating arguments.

## 4. General Coding

- ALWAYS write simple, clear code; avoid unnecessary complexity.
- NEVER include compatibility code for browsers the site does not support
  (e.g. IE11) unless explicitly requested.
- The public web API's URLs, parameters and response keys are a contract with
  external callers (see `docs/dev_guide_conventions.rst`). The front end reads
  that API like any other caller, so a script follows the API's names, even
  misspelled ones such as the `removeable` key; it never renames them.
- ALWAYS apply DRY. Extract repeated logic into a named function in the
  appropriate namespace or module (`utils.js` holds the shared helpers).
- ALWAYS make the minimal changes necessary. Do NOT refactor or clean up code
  outside the scope of the task.
- Prefer early returns and guard clauses over deep nesting.
- Use constants for magic strings and numbers.
- Keep functions focused, and split a script along subject-area lines when one
  grows past a single area of the interface.

## 5. Types (JSDoc for `checkJs`)

- Annotate the parameters and return value of every new or changed function
  with JSDoc, in TypeScript type syntax (`@param {string | null} slug`).
- Describe object shapes once with `@typedef` and reuse the name.
- Avoid `any` (`*`); use `unknown` and narrow it.
- Annotate the shapes of API responses the code reads, so a renamed field
  shows up as a type error rather than as `undefined` at run time.

## 6. Error Handling and Async

- Catch at the smallest scope needed. Do NOT swallow errors: report them to the
  user or the console, and leave the interface in a consistent state.
- Every AJAX call handles failure as well as success; an unhandled failure
  leaves a spinner running or a widget half-rendered.
- For new promise-based code, prefer `async`/`await`, and `Promise.all` for
  independent requests.

## 7. Comments and Documentation

- ALWAYS write self-documenting code: clear names, small functions, minimal
  nesting.
- NEVER add comments that only restate the code, reference a user request, or
  describe modification history.
- ADD comments that explain rationale, non-obvious behavior, or trade-offs,
  such as why a re-render waits for a particular event.
- Keep `src/opus_app/static/js/README.md` accurate when a script's
  responsibilities change.
- UPDATE or remove comments when the code changes.

## 8. Lint

- Each script opens with JSHint directives (`/* jshint ... */`) and a
  `/* globals ... */` list naming the globals it reads. Keep both accurate: add
  a name to `globals` when a script starts using another script's namespace or a
  library global, and remove it when the use goes.
- Spelling in comments and strings is checked by codespell along with the rest
  of `src/`.

## 9. Testing

- Put logic that does not need the DOM (parsing a hash, formatting a number,
  comparing two queries) in a function that takes its inputs as parameters and
  returns its result, so that it can be tested in isolation.
- Check a change in a browser against the behavior it touches, including the
  error paths, and say what was checked in the pull request.
- NEVER change a test to make it pass by weakening assertions or ignoring
  failures. If the implementation is wrong, fix the implementation.

## Summary: Quick Reference

| Area | Do | Avoid |
|------|----|-------|
| Shipping | Plain `.js`, served as written | Build steps, bundlers, `.ts` files |
| Vendored trees | Replace with an upstream release | Editing or linting them |
| Libraries | jQuery, consistently with the surrounding code | Mixing two DOM styles in one function |
| Structure | ES modules with named exports when restructuring | New globals |
| Types | JSDoc checked by `checkJs` | Untyped new functions, `*` |
| API names | The API's own keys, as spelled | Renaming a response key in the client |
