---
name: reading-rule
description: Peek before reading. Use before reading any notes or document file in full, to check whether the memory service already holds a cheaper representation of it.
---

# Reading rule

Before reading a corpus file with Read, call `memory_peek` with the file's path and depth `summary`.

1. `found` true and the text answers what you need: stop. Do not Read the file.
2. Not enough: call `memory_peek` again at `gist`, then `chunk`. Each step costs more tokens than the last.
3. `found` false, or `chunk` is still not enough: Read the file.

Read in full only when the gist is insufficient. A full Read is logged and counts toward the file's access total.
Paths outside the indexed corpus return `found` false; go straight to Read for those.
