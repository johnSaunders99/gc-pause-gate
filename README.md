# GC Pause Gate

壓測之後，這次 JVM 的 p95 停頓有沒有超過預算？給一份 HotSpot 統一 GC 日誌和毫秒預算；本工具在本機輸出結果，也能以 exit code 擋住 CI。不需服務、上傳日誌或安裝套件。

```sh
java src/GcPauseGate.java examples/sample.gc --p95-ms 10
# 3 pauses | p50 3.200 ms | p95 17.400 ms | max 17.400 ms | over_budget (p95 budget 10 ms)
```

需要 JDK 11+。對自己的 Java 程式增加 JVM 參數 `-Xlog:gc*:file=run.gc`，再執行 `java src/GcPauseGate.java run.gc --p95-ms 20 --json`。以 `-` 代替檔名可讀取 stdin。沒有指定預算時，只報數字。

只計算帶單一 `[gc]` 標籤的完整 `GC(n) Pause … Nms` 結束行；忽略開始、子階段和並行活動。每次停頓算一筆，以 nearest-rank 計算分位數；這是 GC 停頓，不是 API 延遲。樣本很少時，p95 可能就是最慢的一次。單檔時輸入一份未重疊的日誌，多檔輪替用法見下方；不支援 JDK 8 舊格式或移除 tags 的輸出。設計依據：[OpenJDK 的統一日誌對照範例](https://cr.openjdk.org/~brutisso/JEP-271/pre-review.00/compare.html)。

**退出碼：** `0` 有可用觀測且未超預算；`1` 超預算；`2` 沒資料、無法讀取或候選行格式不完整。範例數字是合成資料。

**驗證：** `python -m unittest discover -s tests -v`（Python 3.11+、JDK）。測試會另外啟動一個真正的 G1 JVM 產生日誌，不依賴範例時長。

## 和上次壓測比較

```sh
java src/GcPauseGate.java examples/sample.gc --baseline examples/baseline.gc --p95-ms 20 --json
```

這兩份合成日誌分別有 3 和 20 次停頓，p95 為 17.400 和 19.000 ms，`baseline.delta_p95_ms` 是 **本次減基準**（-1.600 ms）。兩份日誌各自計算 nearest-rank，不混合樣本；正值表示變慢，零表示相同。這次選擇基準比較，是為了讓「低於預算、但已經退步」也能被看見。測試涵蓋樣本數不同、正負差、相同基準及真實 G1 JVM 的兩次日誌。

`--baseline` 預設讀一個檔案；輪替日誌可加上 `--baseline-append`。基準缺失、截斷或讀完沒有停頓都退出 2。資料有效時，**預算結果只由本次 p95 決定**；未指定基準的輸出不變。請用相同工作負載、JVM 設定及可比較的觀測區間判讀差值。

在 PowerShell 用真正的 G1 JVM 產生兩份最小日誌：

```powershell
New-Item -ItemType Directory -Path work -Force | Out-Null
javac --release 11 -d work examples/ForcePause.java
Push-Location work
java -Xmx64m -XX:+UseG1GC '-Xlog:gc*:file=before.gc' -cp . ForcePause
java -Xmx64m -XX:+UseG1GC '-Xlog:gc*:file=after.gc' -cp . ForcePause
Pop-Location
java src/GcPauseGate.java work/after.gc --baseline work/before.gc --p95-ms 1000 --json
```

此例用 `System.gc()` 觸發一次真實停頓來驗證輸入管線；每次時長會改變。1000 ms 是演示預算，正式壓測需改用實際服務的預算與負載。產生的 class 和日誌留在忽略的 `work/`，不會隨原始碼上傳。

## 回到最慢停頓的原始行

```sh
java src/GcPauseGate.java examples/sample.gc --slowest 2 --p95-ms 10 --json
```

此例退出 1，另列出 GC(3) 第 6 行 17.400 ms，以及 GC(0) 第 3 行 3.200 ms。選擇定位資訊，是為了讓超預算後可以直接回到日誌調查，不必只拿到一個 p95 數字。`--slowest N` 接受正整數（最大 2147483647），最多回傳本次樣本數；依停頓由大到小排序，同時長依原始行號升序。行號從 1 起算，stdin 也適用；不混入基準日誌的事件。JSON 的 `gc_id` 為字串。

未指定時輸出保持原狀，指定後也不改變分位數或預算退出碼。以同時長／忽略行的合成日誌驗證穩定排序，並用真正 G1 JVM 日誌逐行核對 GC 編號與時長。README 前面的真實 JVM 範例最後一個命令亦可加上 `--slowest 1`。

## 不讓過少的停頓樣本通過 CI

```sh
java src/GcPauseGate.java examples/sample.gc --p95-ms 20 --min-pauses 20 --json
java src/GcPauseGate.java examples/baseline.gc --p95-ms 19 --min-pauses 20 --json
```

第一個範例雖然 p95 低於預算，但只有 3 筆，會退出 2 並在 stderr 顯示 observed 3, required 20，不輸出通過報告；第二個有 20 筆、p95 剛好 19 ms，退出 0。這次先補樣本數閘門，是因為最小 JVM 範例只有一次停頓，預算通過容易被誤當成足夠的壓測證據。`--min-pauses N` 接受正整數，僅限制本次樣本；基準仍提供比較資訊。未指定時保留原本至少一筆的規則。

用已知分布驗證不足、剛好達標與預算失敗，並以真正 G1 JVM 的單筆停頓確認指定 2 筆時會退出 2。門檻是使用者選定的採樣要求，不是 p95 的統計信賴保證；請依工作負載設門檻。

## JVM 輪替成多份檔案時

```sh
java src/GcPauseGate.java run.gc.0 --append run.gc.1 --append run.gc --slowest 3 --json
python examples/rotated_demo.py
```

第一個命令的檔名由使用者明確選定，不自動掃目錄或展開 glob；只合併同一 JVM 程序、同一觀測區間的原始輪替檔。第二個命令在忽略的 work/ 產生真正 G1 輪替日誌（12 次 System.gc），讀完全部保留檔案並清理暫存資料，驗證輸入管線而非服務負載。

選擇多檔讀取，是為了讓停頓預算不只看目前那一份檔案。可重複指定 `--append FILE`，合併後才算分位數及最低樣本數；個別片段可沒有停頓，全部沒有則退出 2。多檔 JSON 增加 `input_files`，slowest 的每筆增加 `file`；同時長依輸入檔順序、再依行號排序。單檔、stdin 及基準原用法不變；本次資料若從 stdin 讀取，不能混用 `--append`。

預設採保守邊界規則：同一實體檔重複指定、跨檔出現完全相同的完整停頓行、缺檔或截斷行都退出 2，不默默雙算或猜測去重。此檢查不辨識換過 decorators 的同一事件，也不驗證檔案是否屬於同一 JVM；請勿混合不同程序。輪替已覆寫的資料無法補回，輸入需先凍結。測試核對真正 JVM 保留日誌中的 12 個 summary，以及空片段、重疊及原始來源位置。

若確認同一次 JVM 的不同片段重複匯出了相同的停頓行，可加 `--dedupe-exact-overlap`：

```sh
python examples/rotated_demo.py --copy-overlap
```

開關只比對完全相同的停頓行，以任一單檔中最大的出現次數為準。例如同一行在第一檔出現 2 次、第二檔出現 3 次，最後計 3 筆而非 1 筆。優先保留先指定檔案的位置，門檻及分位數以保留筆數計算；JSON 另報 `skipped_duplicate_pauses`。同一實體檔仍不能重複指定；沒有把握是同一 JVM 時，不要啟用此選項。

### 基準也有多份輪替檔

```sh
java src/GcPauseGate.java run.gc --baseline old.gc.0 --baseline-append old.gc.1 --baseline-append old.gc --json
python examples/rotated_demo.py --compare-baseline
```

基準和本次各自統計。使用多檔基準時，JSON 在 `baseline.input_files` 回報檔數。`--baseline-append` 需同時提供 `--baseline`，可重複使用；兩者都只接受檔案。基準預設拒絕重疊停頓行（退出 2）；即使本次啟用了 `--dedupe-exact-overlap`，也不會替基準去重。最低筆數仍只限制本次。範例用同一次 JVM 的合併日誌對照原始輪替檔，預期筆數與 p95 一樣，差值為 0。

若確認是同一次 JVM 匯出時複製了基準停頓行，可加 `--baseline-dedupe-exact-overlap`。它需要同時提供 `--baseline` 與 `--baseline-append`，使用上面的完整行去重規則，並在 `baseline.skipped_duplicate_pauses` 回報略過筆數。同一實體檔仍不接受；本次日誌的去重規則和停頓預算不受影響。

```sh
python examples/rotated_demo.py --copy-baseline-overlap
```

此範例故意複製一行真正的 G1 輪替日誌到基準片段，預期基準略過 1 筆，兩邊各保留 12 筆，p95 差值仍為 0。

### 要求基準也有足夠的樣本

```sh
python examples/rotated_demo.py --copy-baseline-overlap --baseline-min-pauses 12
python examples/rotated_demo.py --copy-baseline-overlap --baseline-min-pauses 13
```

`--baseline-min-pauses N` 需要 `--baseline`，接受正整數，只檢查基準合併並去重後的筆數。範例第一個命令有 12 筆並剛好達標；第二個要求 13 筆，退出 2 並回報實際筆數，不產生統計報告。達標後，原有 p95 預算仍只以本次日誌判定。未指定時，基準沿用至少一筆的規則；指定時 JSON 在 `baseline.min_pauses` 記錄門檻。最低筆數不保證基準代表真實工作負載。

### 絕對值沒超標，也能限制相對增幅

```sh
java src/GcPauseGate.java examples/baseline.gc --baseline examples/sample.gc --p95-ms 19 --max-p95-increase-ms 1.5 --json
python examples/rotated_demo.py --compare-baseline --max-p95-increase-ms 0
```

`--max-p95-increase-ms` 需要 `--baseline`，接受非負十進位毫秒值。本次 p95 減去基準 p95 若大於上限，退出 1；恰好相等或改善均通過增幅檢查。若也指定絕對預算（`--p95-ms`），兩者皆需通過。JSON 頂層 `status` 保留絕對預算判定，增幅判定另列在 `baseline.regression_status`（`regressed` 或 `within_limit`）。

第一個命令的絕對值 19 ms 正好達標，但比基準多 1.6 ms，因此仍退出 1。第二個命令用同一次 JVM 的合併日誌對比原始輪替片段，預期增幅為零、退出 0。

### 找到基準的最慢停頓

```sh
python examples/rotated_demo.py --compare-baseline --baseline-slowest 3 --max-p95-increase-ms 0
```

`--baseline-slowest N` 需要 `--baseline`，在 `baseline.slowest` 回報最多 N 筆去重後的基準停頓。每筆包含 GC 編號、毫秒數、檔案與原始行號。時長相同時先按檔案指定順序，再按行號。這是排查資訊，與本次 `--slowest` 完全獨立，不影響預算與增幅判定。

### 逐檔查看輪替日誌貢獻了多少筆

```sh
python examples/rotated_demo.py --copy-baseline-overlap --show-file-counts --max-p95-increase-ms 0
```

加入 `--show-file-counts` 後，JSON 的 `file_counts` 與 `baseline.file_counts` 各自依輸入順序列出檔名、保留筆數 `pauses` 和略過的重複筆數 `skipped_duplicate_pauses`。讀 stdin 時檔名為 `-`。空輪替片段會列出兩個零；完全重疊的片段則可能保留零筆但略過數不為零。範例用真正 G1 輪替檔比較，基準的額外複製檔顯示保留 0、略過 1。

### 直接讀取 gzip 輪替檔

```sh
python examples/rotated_demo.py --compare-baseline --gzip-baseline --max-p95-increase-ms 0
```

以不分大小寫的 `.gz` 副檔名辨識 gzip；本次、基準和輪替片段都可以混用壓縮與純文字。檔案保持唯讀，不會解壓落地。行號以解壓後的 UTF-8 文字為準、來源仍指向壓縮檔；`-` 仍只接受純文字。範例以合併的純文字對比同一份 G1 日誌的 gzip 片段，預期樣本及 p95 相同。gzip 讀取、校驗或 UTF-8 解碼失敗會退出 2，不輸出部分結果。

### 避免混入另一個 JVM 的輪替日誌

```sh
python examples/rotated_demo.py --compare-baseline --gzip-baseline --require-consistent-pid --max-p95-increase-ms 0
```

用 [HotSpot `-Xlog`](https://docs.oracle.com/en/java/javase/17/docs/specs/man/java.html) 的 `pid,level,tags` 或 `pid,tags` 裝飾欄位產生日誌，再設定 `--require-consistent-pid`。工具要求每筆保留的停頓摘要都具有一致的首欄 PID；本次與基準分別檢查，兩組可有不同 PID。混入不同 PID 或欄位格式不符時，退出 2 並指出來源檔與行號，不輸出統計；成功時 JSON 會列出 `pid` 及適用時的 `baseline.pid`。空片段不提供 PID 證據。不要拿此選項解讀只有 TID 的日誌，或將相同 PID 視為不同主機、不同開機期間一定是同一程序。

### 分辨不同主機上相同的 PID

```sh
python examples/rotated_demo.py --compare-baseline --gzip-baseline --require-consistent-jvm --max-p95-increase-ms 0
```

跨主機收集時，請用 HotSpot 的 `hostname,pid,level,tags` 或 `hostname,pid,tags`，並使用 `--require-consistent-jvm` **取代** `--require-consistent-pid`。同一組的每筆保留停頓都須具有相同的 `hostname` 和 `pid`，基準及本次各自檢查。主機名按日誌中的 ASCII 字串精確比對（可含點、底線及連字號）。不同主機但 PID 一樣仍為退出 2，且不輸出統計。這不能辨識同主機的 PID 重用。

需要保留 JVM 運行時間時，也可選 `uptime,hostname,pid,level,tags`（或省略 `level`）。工具接受 HotSpot 輸出的首欄 `[0.123s]`，不把運行時間當作來源的一部分；不接受錯序或不正確的單位格式。可重現範例：

```sh
python examples/rotated_demo.py --compare-baseline --gzip-baseline --require-consistent-jvm --with-uptime --max-p95-increase-ms 0
```

日誌也可選用 uptimemillis，以 [123ms] 格式記錄運行時間。將上例的 --with-uptime 換成 --with-uptimemillis 即可重現。

帶毫秒運行時間的真實日誌也可重現 gzip 基準的重疊去重：

    python examples/rotated_demo.py --copy-baseline-overlap --gzip-baseline --require-consistent-jvm --with-uptimemillis --baseline-slowest 1 --max-p95-increase-ms 0

基準應恰好略過一筆，與合併日誌的停頓筆數、p95 相同。

若日誌帶有運行時間、主機名及 PID，`--slowest` 與 `--baseline-slowest` 的 JSON 會保留 `uptime` 原文（如 `1.020s` 或 `120ms`）。它是停頓發生時的 JVM 運行時間，不是停頓耗時。即使 GC 編號及耗時相同，只要運行時間不同，整行就不同，兩筆都會保留。

## 下一個可驗證的改進
讓文字版最慢停頓清單也能顯示運行時間，並驗證舊格式日誌的文字輸出不變。
