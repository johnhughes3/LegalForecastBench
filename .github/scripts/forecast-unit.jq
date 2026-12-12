# Only the encrypted census carries unit identifiers. Route an exact cell
# to the existing singleton or whole-case CLI without printing it in Actions.
map(select(.cell_id == $id))
| if length != 1 then error("expected one frozen cell") else .[0] end
| if (.required_unit_ids | type) != "array" or (has("unit_id") | not)
  then error("incomplete frozen cell")
  elif .required_unit_ids == [.unit_id] and (.unit_id | type) == "string"
    and (.unit_id | test("\\S")) and (.unit_id | explode | all(. >= 32))
  then .unit_id
  elif (.required_unit_ids | length) > 1 and .unit_id == null
  then ""
  else error("unit selector disagrees with frozen cell")
  end
