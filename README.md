# GC Pause Gate

壓測之後，這次 JVM 的 p95 停頓有沒有超過預算？給一份 HotSpot 統一 GC 日誌和毫秒預算；本工具在本機輸出結果，也能以 exit code 擋住 CI。不需服務、上傳日誌或安裝套件。

```sh
java src/GcPauseGate.java examples/sample.gc --p95-ms 10
# 3 pauses | p50 3.200 ms | p95 17.400 ms | max 17.400 ms | over_budget (p95 budget 10 ms)
```

需要 JDK 11+。對自己的 Java 程式增加 JVM 參數 `-Xlog:gc*:file=run.gc`，再執行 `java src/GcPauseGate.java run.gc --p95-ms 20 --json`。以 `-` 代替檔名可讀取 stdin。沒有指定預算時，只報數字。

只計算帶單一 `[gc]` 標籤的完整 `GC(n) Pause … Nms` 結束行；忽略開始、子階段和並行活動。每次停頓算一筆，以 nearest-rank 計算分位數；這是 GC 停頓，不是 API 延遲。樣本很少時，p95 可能就是最慢的一次。輸入一份未重疊的日誌；不支援 JDK 8 舊格式或移除 tags 的輸出。設計依據：[OpenJDK 的統一日誌對照範例](https://cr.openjdk.org/~brutisso/JEP-271/pre-review.00/compare.html)。

**退出碼：** `0` 有可用觀測且未超預算；`1` 超預算；`2` 沒資料、無法讀取或候選行格式不完整。範例數字是合成資料。

**驗證：** `python -m unittest discover -s tests -v`（Python 3.11+、JDK）。測試會另外啟動一個真正的 G1 JVM 產生日誌，不依賴範例時長。

## 和上次壓測比較

```sh
java src/GcPauseGate.java examples/sample.gc --baseline examples/baseline.gc --p95-ms 20 --json
```

這兩份合成日誌分別有 3 和 20 次停頓，p95 為 17.400 和 19.000 ms，`baseline.delta_p95_ms` 是 **本次減基準**（-1.600 ms）。兩份日誌各自計算 nearest-rank，不混合樣本；正值表示變慢，零表示相同。這次選擇基準比較，是為了讓「低於預算、但已經退步」也能被看見。測試涵蓋樣本數不同、正負差、相同基準及真實 G1 JVM 的兩次日誌。

`--baseline` 必須是可讀且有完整停頓的檔案；缺失、截斷或沒有停頓都退出 2。它只增加比較資訊，**退出碼仍由本次 p95 預算決定**；未指定此選項的輸出不變。請用相同工作負載、JVM 設定及可比較的觀測區間判讀差值。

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

## 下一個可驗證的改進
1. 以真實 JVM 產生的輪替日誌驗證多檔讀取，不重複計算邊界事件。
