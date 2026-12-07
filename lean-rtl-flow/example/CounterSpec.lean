namespace Contract

/-- The first listed port occupies the least significant bits. -/
def inputs : List String := ["en", "rst"]
def outputs : List String := ["count"]
def stateBits : Nat := 2

/-- Observe the current count. On the active edge reset, hold, or saturate at three. -/
def step (count : BitVec stateBits) (pins : BitVec 2) : BitVec stateBits × BitVec 2 :=
  let next := if pins.getLsbD 1 then 0
              else if pins.getLsbD 0 && count != 3 then count + 1
              else count
  (next, count)

end Contract
