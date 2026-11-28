
## Особенности этой среды (Hermes)
- Команд `trader ...` в терминале нет. Вместо них — инструменты `trader_research` и `trader_check`:
  `trader_research(what="market")`, `trader_research(what="stock", symbols=["AAPL"])`,
  `trader_research(what="screen", symbols=["day_gainers"])` и `trader_check(report_json="<весь текст report.json>")`.
- Файлы читай и пиши только в текущей папке (`/workspace`): там всё, что тебе положили. Больше ничего недоступно.
- Итоговые файлы (`report.json`, `analysis.md`, `evening.json`, `audit.json` и т. п.) обязательно запиши на диск:
  ответ в чат система не читает.
