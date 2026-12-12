# An absent dispatch field may only mean "all cases" on an unscoped run.
# Reject values that shell command substitution would silently change.
.inputs
| if type != "object" then error("missing dispatch inputs")
  elif has($field) then .[$field]
  else ""
  end
| if type != "string" then error("invalid case selector")
  elif $scoped == "false" and . == "" then .
  elif $scoped == "true" and test("\\S") and (explode | all(. >= 32)) then .
  else error("case selector disagrees with dispatch scope")
  end
