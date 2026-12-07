import Refinement
import Imported

open RTLFlow

namespace Counter

abbrev Count := Fin 4

structure Input where
  reset : Bool
  enable : Bool
  deriving DecidableEq

/-- On each rising edge, reset wins. Enabled addition saturates at three. -/
def reference (q : Count) (i : Input) : Count :=
  if i.reset then 0 else if i.enable then
    ⟨min (q.val + 1) 3, Nat.lt_succ_of_le (Nat.min_le_right _ _)⟩
  else q

def tick (next : Count → Input → Count) : Machine Count Input Count := fun q i =>
  let q' := next q i
  (q', q')   -- Sample the output after the rising edge.

def good (q : Count) (i : Input) := Imported.saturating q i.reset i.enable
def bad (q : Count) (i : Input) := Imported.wrapping q i.reset i.enable

theorem good_step : ∀ (q : Count) (rst en : Bool),
    good q ⟨rst, en⟩ = reference q ⟨rst, en⟩ := by decide

private theorem from_same_state (q : Count) (xs : List Input) :
    observations (tick good) q xs = observations (tick reference) q xs := by
  refine trace_refines (tick good) (tick reference) (fun _ _ => True) Eq ?_ q q xs rfl ?_
  · intro r s i same _
    subst s
    exact ⟨good_step r i.reset i.enable, good_step r i.reset i.enable⟩
  · induction xs generalizing q with
    | nil => trivial
    | cons i tail ih => exact ⟨trivial, ih _⟩

/-- All possible two-state power-up counts and every finite input trace after reset. -/
theorem after_reset (powerUp : Count) (en : Bool) (xs : List Input) :
    observations (tick good) powerUp (⟨true, en⟩ :: xs) =
      0 :: observations (tick reference) 0 xs := by
  have reset_ok : good powerUp ⟨true, en⟩ = 0 := good_step powerUp true en
  simp only [observations, tick, reset_ok]
  exact congrArg (List.cons 0) (from_same_state 0 xs)

private def alphabet : List Input :=
  [⟨false, false⟩, ⟨false, true⟩, ⟨true, false⟩, ⟨true, true⟩]

private def suffixes : Nat → List (List Input)
  | 0 => [[]]
  | n + 1 => (suffixes n).flatMap fun tail => alphabet.map (· :: tail)

/-- Check increasing lengths after one fixed synchronous reset. -/
def witness : Option (List Input) := (List.range 5).findSome? fun n =>
  ((suffixes n).map (⟨true, false⟩ :: ·)).find? fun xs =>
    observations (tick bad) 0 xs != observations (tick reference) 0 xs

theorem wrapping_disagrees : ∃ xs, witness = some xs ∧ ∀ powerUp : Count,
    observations (tick bad) powerUp xs ≠ observations (tick reference) powerUp xs := by
  refine ⟨⟨true, false⟩ :: List.replicate 4 ⟨false, true⟩, ?_, ?_⟩
  · decide
  · decide

end Counter

#print axioms Counter.after_reset
#print axioms Counter.wrapping_disagrees

open Counter in
def main : IO Unit := do
  let some xs := witness | throw (IO.userError "counterexample search exhausted")
  let expected := observations (tick reference) 0 xs
  let actual := observations (tick bad) 0 xs
  for (i, (e, a)) in xs.zip (expected.zip actual) do
    IO.println s!"WITNESS {i.reset.toNat} {i.enable.toNat} {e.val} {a.val}"
