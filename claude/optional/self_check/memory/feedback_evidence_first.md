---
name: evidence-first
description: 證據優先：下結論、提修法、講一段程式的行為之前先拿到證據；有程式就直接讀，沒程式才埋 log，推理就是猜
metadata:
  type: feedback
---

下結論、提修法、講一段程式的行為之前先拿到證據。沒有證據的結論是猜。

**How to apply:**
- 證據從哪來：程式讀得到就直接讀，把改動牽連到的程式 trace 過、讀完；拿不到程式才埋 log。
- 不加 log 改一個測一個去驗證猜測。
- 執行時才有的數字（例如 3D 場景裡的數值）程式讀不出來，log 是那裡的證據。
- 使用者否定一句話時，先分清楚否定罩到哪一段，其餘的照留。見 [[feedback_interpretation_fidelity]]
