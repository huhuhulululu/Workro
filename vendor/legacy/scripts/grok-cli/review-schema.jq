# review-schema.jq — 按 review-schema.json 逐项复核一份 review 结论（输入 = 结论对象本身）
# grok-cli/audit.sh 与 cursor-cli/audit.sh 共用；用法：jq -e -f review-schema.jq <结论.json>（不合 → 非零）
# 为什么本地复核而不信模型侧的 schema 约束：CLI 版本漂移会让约束静默失效（审计门要防的正是这种事故）
def nonempty: type == "string" and length >= 1;
def posint: type == "number" and . == floor and . >= 1;
def finding: type == "object"
  and ((keys - ["severity","title","body","file","line_start","line_end","confidence","recommendation"]) | length == 0)
  and (.severity | IN("critical","high","medium","low"))
  and (.title | nonempty) and (.body | nonempty) and (.file | nonempty)
  and (.line_start | posint) and (.line_end | posint)
  and (.confidence | type == "number" and . >= 0 and . <= 1)
  and (.recommendation | type == "string");
type == "object"
  and ((keys - ["verdict","summary","findings","next_steps","skipped_routes"]) | length == 0)
  and (.verdict | IN("approve","needs-attention"))
  and (.summary | nonempty)
  and (.findings | type == "array" and all(.[]; finding))
  and ((has("next_steps") | not) or (.next_steps | type == "array" and all(.[]; nonempty)))
  and ((has("skipped_routes") | not) or (.skipped_routes | type == "array" and all(.[]; type == "object" and (.name | nonempty) and (.reason | type == "string"))))
