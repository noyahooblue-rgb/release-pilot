# 判断点怎么配

程序控制流程，判断点只从固定选项里选一个。模型失败、超时、答得不合规，都转给人选。
目前接上的判断点：`build_failure`（构建失败是代码问题还是环境问题）。它只影响页面提示，不会触发构建或放行。

## 四档

| 档 | 做法 |
|---|---|
| 人工（默认） | 规则判断不了的由人选，不调用模型 |
| 陪跑 | 模型在后台答，人选完才显示它的答案 |
| 建议 | 先显示模型的答案和日志原文，由人决定 |
| 自动 | 直接采用模型的答案，人可以改 |

在“凭据与审计”页切换，只有系统管理员能改。“建议”要 30 个、“自动”要 100 个不重复的真实案例，且没有严重错误；不够时按陪跑处理。换模型、换参数或改提示词，成绩从零重新算。

## 配置

启动时加 `--config config.yaml`：

```yaml
models:
  - name: main
    base_url: http://model.example.internal/v1
    model: demo-model
    internal: true            # 只有部署在公司内网的模型才能写 true
    credential: model_primary # 密钥在“凭据与审计”页录入；不需要密钥就删掉这行
    extra_body:               # 按模型服务的说明填，可不写
      thinking: {type: disabled}
judges:
  build_failure:
    mode: manual
    models: [main]            # 按顺序尝试，可写多个
```

- 内部数据只发给 `internal: true` 的模型，失败也不会改发外网模型。
- 一次判断最多等 3 分钟。同一模型连续失败 5 次，暂停 10 分钟不再调用。
- 判断用到的日志先去掉凭据和路径再保存，90 天后清空，只留结论。

## 考题

```
python tools/judge_exam.py --config config.yaml --model main --real cases.jsonl
```

每行一题：`{"material": "日志", "answer": "code"}`。案例含内部日志，只放部署机，不进仓库。不加 `--real` 只算练习，不计成绩。
