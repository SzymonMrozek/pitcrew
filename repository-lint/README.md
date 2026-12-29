# repository-lint

A macOS Swift package for 26 SwiftSyntax checks, a changed-line Git runner,
standard SwiftLint integration, and a nested-call formatter. It parses each
file once, scans up to four files concurrently, sorts diagnostics, and records
SQLite timings. It is independent of the app's Swift package graph.

## Use it

Pin a `repository-lint-vX.Y.Z` release of Pitcrew as a submodule. From your
consumer repository, run:

```bash
Tools/pitcrew/repository-lint/run.sh --self-test
Tools/pitcrew/repository-lint/run.sh --base main
Tools/pitcrew/repository-lint/run.sh --all --custom-only --json
Tools/pitcrew/repository-lint/run.sh --format-nested-calls
```

Requires macOS 13+, an Xcode toolchain supporting Swift 6, Git, and standard
macOS command-line tools. Install SwiftLint separately and provide `.swiftlint.yml`
in your repository, or use `--custom-only`. SwiftSyntax is pinned in Package.swift.
The launcher builds a release binary on first use and runs it directly on warm
calls. Cold builds compile SwiftSyntax and can take several minutes.

The caller's Git repository supplies files and diffs. Tracked changes and
untracked Swift files are included; deleted files are ignored. Custom findings
are filtered to changed lines, including multiline spans. Standard SwiftLint
checks complete changed files. `--all` checks all tracked Swift files.

## Rules

These are the IDs that diagnostics print and `disabledRules` takes. An exception
is a comment such as `// lint:allow-custom-color: reason`.

| Rule | What it asks for | Exception |
| --- | --- | --- |
| `design_system_color` | Color tokens as defined, without system colors, literals or opacity tweaks | `lint:allow-custom-color`, or `lint:allow-custom-color-file` for a whole file |
| `design_system_radius` | Radius tokens for corner radii | `lint:allow-custom-radius` |
| `design_system_sheet` | The design system's sheet presentation and components | `lint:allow-custom-sheet` |
| `design_system_spacing` | Spacing tokens for padding, stack spacing and insets | `lint:allow-custom-spacing` |
| `design_system_typography` | Design-system text and typography styles for fonts, tracking and line spacing | `lint:allow-custom-typography` |
| `interactor_coordinator_ownership` | A strong, nonoptional `let` coordinator in an interactor | |
| `manual_test_double` | Spyable or Stubable instead of a handwritten double | `lint:allow-manual-double`, or a `Spyable cannot` or `Stubable cannot` note above |
| `nested_call_arguments` | Outer call arguments on new lines when one contains a multiline call | |
| `no_comments` | Names and types instead of comments | `lint:allow-comment` |
| `no_coordinator_in_view_model` | Navigation through the interactor, with no coordinator stored in a view model | |
| `no_current_locale` | `CurrentLocaleProvider` instead of the system locale | |
| `no_direct_injected` | `@Dependency` instead of `@Injected` | |
| `no_direct_injected_import` | `import DependencyInjection` instead of `import Injected` | |
| `no_eager_dependency` | Default lazy `@Dependency` resolution, not `resolve: .eager` | |
| `no_sf_symbols` | Exported design assets instead of SF Symbols | |
| `on_appear_task` | `.task` or `.task(id:)` for async work the view owns | `lint:allow-on-appear-task` |
| `redundant_main_actor` | No explicit `@MainActor` where isolation already defaults to it | `lint:allow-main-actor` |
| `shared_currency_format` | Money formatted with CurrencyFormatting | `lint:allow-currency-format` |
| `shared_number_format` | Plain numbers formatted with NumberFormatting | `lint:allow-number-format` |
| `shared_percentage_format` | Percentages formatted with PercentageFormatting | `lint:allow-percentage-format` |
| `single_use_dependency` | A local `@Dependency var` when only one function reads it | `lint:allow-member-dependency` |
| `test_context_setup` | A `TestContext` for setting up the subject under test | `lint:ignore-test-context`, or `lint:ignore-test-context-file` for a whole file |
| `unscoped_observation_tracking` | An owner-held `ObservationLifetime` that releases observation registrations | `lint:allow-unscoped-observation` |
| `unstable_foreach_identity` | Stable element IDs in `ForEach`, not collection indices | |
| `unused_bindable` | `@Bindable` only when the view reads a `$model` binding | |
| `view_helper_in_foreach` | A focused `View` for each `ForEach` row, not a helper method | `lint:allow-view-helper-row` |

## Repository conventions

The rules assume `Modules/<category>/<module>/` source layout, `Generated/`
exemptions, `.tests.swift` tests, Interactor/ViewModel names, a DependencyInjection
wrapper, and shared CurrencyFormatting/PercentageFormatting/NumberFormatting modules. These are
opinionated reference rules. Read [ARCHITECTURE.md](ARCHITECTURE.md) before adapting
them to another architecture.

Public fixtures use neutral `DesignColor`, `DesignSpacing`, `DesignRadius`,
`DesignTypography` and `DesignText` names. Keep your own naming and module
name pattern in a JSON file and pass `--rules-config path/to/rules.json`.
See [examples/rules.json](examples/rules.json) for the complete schema. The first
four fields are required when supplying a file; an invalid file fails the command.
The module pattern is a regular expression matched against names under
`Modules/UIComponents/`; new matching modules are exempt automatically. Use a
negative lookahead for any consumer that shares the prefix but should still be
checked, for example `^Design(?!Charts$).+$`. Invalid patterns fail before linting.
The options replace defaults. Configuration is passed to every parallel inspection;
it does not rewrite source, so diagnostic offsets remain unchanged. `--self-test`
always exercises the bundled neutral fixtures.

The configuration controls design-system names and module exemptions, the custom
color factory name, and generated paths excluded from nested-call formatting.
Four optional fields fit the rules to other repositories:

- `sourceRoot` treats a subdirectory as the repository root, for Swift code in a
  monorepo such as `ios/`. Only files under it are checked; rules, exemptions and
  `formatExcludedPrefixes` see paths relative to it, diagnostics print repository
  paths, and standard SwiftLint reads `<sourceRoot>/.swiftlint.yml`.
- `disabledRules` lists rule IDs whose findings aren't reported, for conventions a
  project doesn't share. Unknown IDs fail the command.
- `fontFactories` lists static `Font` members that are design-system fonts, so
  `.font(.brandUI(.body))` passes `design_system_typography`.
- `allowedCommentPrefixes` lists comment prefixes `no_comments` accepts, such as
  a tracked `shortcut:` marker. Like a `lint:` exception, such a note may wrap
  onto the comment lines directly below it.

[examples/lint-swift-diff.sh](examples/lint-swift-diff.sh) and
[examples/mise.toml](examples/mise.toml) show consumer integration.

```bash
# Stable IDs and exact diagnostic lines for 408 examples across 26 rules:
./repository-lint/run.sh --self-test
# Build production first; tests run the CLI in temporary consumer Git repos:
REPOSITORY_LINT_BINARY="$(git rev-parse --path-format=absolute --git-common-dir)/repository-lint/build/release/repository-lint" \
swift test --package-path repository-lint \
  --scratch-path .build-tools/repository-lint-tests -c release
python3 repository-lint/Tests/test_launcher.py
# Custom-rule timings (exclude standard SwiftLint):
./repository-lint/run.sh --all --benchmark 5 --jobs 4
```

The native tests also run the examples with CRLF, leading blank lines, and
indentation, and cover diff filtering, untracked and deleted files, filenames
with spaces, JSON output, configurable naming, formatter exclusions, raw strings,
nested comments, modifier exemptions, and closure boundaries. Launcher tests
check cache reuse/invalidation and failed-build recovery without compiling Swift.

The `no_comments` rule rejects comments, so names and types carry intent. It
accepts a file header of plain comments followed by a blank line, tool
directives (`swiftlint:`, `swiftformat:`, `sourcery:`, `swift-tools-version:`),
`lint:` exceptions and `Spyable cannot`/`Stubable cannot` notes. Keep a constraint the code cannot
express with `// lint:allow-comment: reason`; the reason may wrap onto the
comment lines directly below. In a diff run only comments on changed lines
fail, so untouched comments next to changed code don't. Sources under
`Generated/` and files whose header has a plain comment starting with
`Generated using`, `DO NOT EDIT` or `@generated` are exempt.

The `no_current_locale` rule rejects direct system locale reads and typed shorthand
locale defaults. Resolve `CurrentLocaleProvider` through dependency injection;
only `Modules/Utilities/CurrentLocale/Implementation/` reads the system locale.
Generated sources are exempt.

## Cache and metrics

The release cache lives in `repository-lint/` under the consumer's Git common
directory, so every worktree reuses the same executables. Each version is copied
with its resource bundles to `bin/<key>`, keyed by a hash of source and resource
contents, the file list, the manifest, lockfile, launcher and selected compiler;
switching back to an older release reuses its executable. The five most recently
used versions are kept. `REPOSITORY_LINT_CACHE_DIR` moves the whole cache and
`REPOSITORY_LINT_BUILD_DIR` selects a different absolute scratch path. Builds
serialize through a recoverable PID lock; warm calls do not lock.

Metrics default to `repository-lint/metrics.sqlite3` under the Git common directory,
shared across worktrees. Set `SWIFTLINT_METRICS_DB` to retain a consumer's existing
location. The schema preserves historical rows and reports custom wall time,
parse time and traversal time; parallel phase sums are not elapsed wall time.

## Add a rule

Add its stable identifier and message to `Sources/RepositoryLint/Rule.swift`,
inspect the appropriate syntax node in the shared visitor, and report through
`emit`. Add at least three named passing and failing cases to
`Sources/RepositoryLint/Resources/Examples.json`, including exceptions and paths.
Keep examples valid Swift so parser recovery does not hide missing checks.
Run the self-test, native tests and launcher tests before review.
