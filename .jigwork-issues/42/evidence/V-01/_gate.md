# テストのゲートの記録(V-01 の共通の出どころ)

- コマンド: `jig gate`(今の HEAD に対して実行。sandbox の中で一時の PostgreSQL が立たないため、DB を使うテストは pytest を直に流さず、ゲートの記録の `cases` から名前で結果を引いた)
- 記録の要点: `id: gate.test`、`ok: true`、`commit: 2282d5c`(HEAD と一致)、`base: ff323e6`、`red: 481a734`、`tests: 170`、`failed: 0`
- 手順の終了コード: install 2 つ・test 3 つ(backend の pytest、frontend の vitest、frontend の playwright)がすべて exit 0
- `weaken` に 1 件(規則 G3、`.jigwork/records/issues/42/log.jsonl`、severity: review)。記録のファイルの話で、この検証の受入基準の判定には使っていない(記録は開いていない)。
- 補足: `jig gate --help` と呼んだが、使い方は出ずにゲートが走って上の記録を返した。
- 直に流せた分: `.venv/bin/pytest -p no:cacheprovider --import-mode=importlib tests/test_i42_lock_log.py -k tc10`(DB を使わない単体のテスト)→ 7 passed。
