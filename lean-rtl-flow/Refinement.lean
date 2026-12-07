namespace RTLFlow

/-- One input event advances the state and produces the observation for that event. -/
abbrev Machine (S I O : Type) := S → I → S × O

def observations (m : Machine S I O) (s : S) : List I → List O
  | [] => []
  | i :: rest => (m s i).2 :: observations m (m s i).1 rest

/-- Input legality is specified on the reference state, independently of the RTL. -/
def legalTrace (spec : Machine S I O) (allows : S → I → Prop) (s : S) : List I → Prop
  | [] => True
  | i :: rest => allows s i ∧ legalTrace spec allows (spec s i).1 rest

/-- A reset/initialization proof supplies `initial`. The step obligation includes the
    observable outputs, so preserving an unrelated state predicate is insufficient. -/
theorem trace_refines (rtl : Machine R I O) (spec : Machine S I O)
    (allows : S → I → Prop) (rel : R → S → Prop)
    (step_ok : ∀ r s i, rel r s → allows s i →
      rel (rtl r i).1 (spec s i).1 ∧ (rtl r i).2 = (spec s i).2)
    (r : R) (s : S) (inputs : List I) (initial : rel r s)
    (legal : legalTrace spec allows s inputs) :
    observations rtl r inputs = observations spec s inputs := by
  induction inputs generalizing r s with
  | nil => rfl
  | cons i rest ih =>
    obtain ⟨allowed, tailLegal⟩ := legal
    obtain ⟨nextRelated, sameOutput⟩ := step_ok r s i initial allowed
    simp only [observations]
    rw [sameOutput, ih _ _ nextRelated tailLegal]

/-- Safety under a reference-defined observation (e.g. data only while valid). -/
def safeTrace (step : S → I → S) (ok : S → I → Prop) (s : S) : List I → Prop
  | [] => True
  | i :: rest => ok s i ∧ safeTrace step ok (step s i) rest

theorem invariant_trace (step : S → I → S) (ok : S → I → Prop) (inv : S → Prop)
    (advance : ∀ s i, inv s → inv (step s i)) (observe : ∀ s i, inv s → ok s i)
    (s : S) (inputs : List I) (initial : inv s) : safeTrace step ok s inputs := by
  induction inputs generalizing s with
  | nil => trivial
  | cons i rest ih => exact ⟨observe s i initial, ih _ (advance s i initial)⟩

end RTLFlow
