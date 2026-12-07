# Tutorial: FAS+ in twenty minutes

This is a hands-on tour. Type the snippets into `tour.fas` as you go and run
each one with:

```bash
./bin/fas run tour.fas
```

No installation is needed beyond Python 3.11; `./bin/fas` puts the repository
root on `sys.path` by itself.

---

## 1. Hello, world

```fas
function main() {
    print("Hello, FAS+")
}
```

`main` is the entry point. It takes no parameters — command line arguments come
from `std.process.arguments()`.

## 2. Values and variables

```fas
function main() {
    let name = "FAS+"
    var count = 3
    count += 1
    print(name)
    print(count)
}
```

* `let` binds immutably, `var` binds mutably.
* Every binding needs an initializer. There are no implicit defaults.
* `const` declares a compile-time constant, which is inlined at every use:

  ```fas
  const LIMIT: Int = 10
  ```

## 3. Control flow

```fas
function classify(n: Int) -> String {
    if n < 0 {
        return "negative"
    }
    if n == 0 {
        return "zero"
    }
    return "positive"
}

function main() {
    for n in -1..=1 {
        print(classify(n))
    }
}
```

`if` and `match` are expressions; the last expression in a block is the block's
value. So this is legal:

```fas
let label = if count > 0 { "some" } else { "none" }
```

## 4. Collections

```fas
function main() {
    var names = ["ada", "grace", "alan"]
    names.push("edsger")
    print(names.len())

    let scores = { "ada": 10, "grace": 12 }
    print(scores["ada"])

    let tags = { "math", "logic", "math" }
    print(len(tags))
}
```

Lists, maps and sets are **move types**: assigning them transfers ownership.
Use `.clone()` when you really need a copy.

## 5. Functions and closures

```fas
function apply(f: function(Int) -> Int, value: Int) -> Int {
    return f(value)
}

function main() {
    print(apply((n: Int) => n * 2, 21))
}
```

Closures capture by value, so a captured number is a snapshot of the value at
closure creation time. Mutations made inside a closure do not escape it — use
collections (which are shared through mutation of their contents) or return the
new value.

## 6. Structures and methods

```fas
struct Counter {
    value: Int,
}

impl Counter {
    function bump(amount: Int) -> Counter {
        return Counter { value: self.value + amount }
    }
}

function main() {
    let start = Counter { value: 0 }
    let next = start.bump(5)
    print(next.value)
}
```

`self` is implicit and always first. Mutating methods (like `list.push`)
require a `var` binding.

## 7. Enumerations and matching

```fas
enum Shape {
    Circle(Float),
    Square(Float),
}

function area(shape: Shape) -> Float {
    return match shape {
        Shape.Circle(r) => 3.14159 * r * r,
        Shape.Square(side) => side * side,
    }
}

function main() {
    print(area(Shape.Circle(2.0)))
}
```

An arm that needs statements uses a block:

```fas
match shape {
    Shape.Circle(r) => { print("radius " + string(r)) },
    _ => { print("other") },
}
```

## 8. Option and Result

```fas
function divide(a: Int, b: Int) -> Result<Int, String> {
    if b == 0 {
        return Err("division by zero")
    }
    return Ok(a / b)
}

function main() {
    print(divide(10, 2).unwrap_or(0))

    match divide(1, 0) {
        Ok(value) => print(value),
        Err(message) => print("error: " + message),
    }
}
```

`?` returns early with the error, which is usually what you want:

```fas
function chain() -> Result<Int, String> {
    let a = divide(10, 2)?
    let b = divide(a, 1)?
    return Ok(b)
}
```

## 9. Interfaces

```fas
interface Valued {
    function value() -> Int
}

struct Coin { amount: Int }

impl Valued for Coin {
    function value() -> Int {
        return self.amount
    }
}
```

Interface-typed values dispatch on the runtime type.

## 10. Modules

```fas
import std.math
import std.collections

function main() {
    print(math.sqrt(2.0))
    let stack = collections.Stack<Int>.new()
    stack.push(1)
    print(stack.pop())
}
```

Modules live in `stdlib/std/<name>.fas`. See
`docs/reference/stdlib.md` for what each one offers.

## 11. Concurrency

```fas
import std.async

function main() {
    let handle = spawn (6 * 7)
    print(await handle)

    let squares = async.parallel_map([1, 2, 3], (n: Int) => n * n)
    print(squares)
}
```

`spawn` starts a real thread, `await` joins it and re-raises any error.
`async function` declarations return `Task<T>` when called.

## 12. Tests

Put a test in the same file — or in `tests/` — as a top-level function whose
name starts with `test_`:

```fas
import std.math

function test_square_root() {
    assert math.sqrt(16.0) == 4.0
}
```

```bash
./bin/fas test tour.fas
# ok   tour::test_square_root
# 1 passed, 0 failed, 1 total
```

## 13. Where to go next

* `examples/` — complete programs: fizzbuzz, word counting, a todo list, a bank
  transfer, an inventory, concurrency.
* `docs/reference/stdlib.md` — the full standard library.
* `docs/specification/language.md` — the exact rules.
* `docs/architecture/implementation.md` — how the compiler works.

```bash
./bin/fas new myproject       # scaffold
./bin/fas run src/main.fas    # run
./bin/fas check src/main.fas  # type-check only
./bin/fas fmt src/main.fas    # format
./bin/fas lint src/main.fas   # warnings
./bin/fas build src/main.fas  # emit .fasc bytecode
./bin/fas doc stdlib          # generate HTML docs
```
