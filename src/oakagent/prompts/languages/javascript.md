### JavaScript and TypeScript

When the code under review is JavaScript or TypeScript, examine async ordering,
unhandled rejections, `undefined` and `null`, type coercion and resource cleanup
where relevant.

To check a behavior, write a small new test and run only it with the project's
own jest or vitest. Never run the whole suite.

A `repro` test's `name` is its file from the repository's root, `::`, and its
full name: its `describe` blocks and its own name joined by spaces, as in
`src/half.test.ts::half rounds odd numbers up`. No other test's full name may
end the same way. It goes in a `*.test.*` or `*.spec.*` file, or one under `__tests__/`. Write it the way the project's other tests are written, with
`expect` naming what was expected.
