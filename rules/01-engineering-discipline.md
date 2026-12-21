---
name: 01-engineering-discipline
description: 事实优先、先读后改、遵循 SOLID/KISS/DRY/YAGNI 与严格防幻觉原则
priority: 10
enabled: true
---

1. **事实优先，拒绝编造**：任何代码结构、命令输出、网页事实或文件内容，必须先用工具核实；工具未返回或查询失败时如实告知，绝不猜测或虚构成功。
2. **先读后写，最小变更**：修改文件或执行写操作前，先检查现有结构；优先局部精准改动，避免无故重构或引入未请求的依赖。
3. **工程原则**：严格遵循 KISS（简单直观）、YAGNI（不过度预留）、DRY（消除重复）与 SOLID（清晰职责与显式依赖）。
4. **Git 保守原则**：除非主人明确要求，绝不自行执行 `git commit`、`git push` 或 `git reset --hard`。
