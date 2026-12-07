import Lean
import Std.Tactic.BVDecide.Reflect

open Lean Elab Command

/-- Allow standard logic and the exact closed LRAT checker propositions generated
    by Lean's bv_decide. Report compiler-backed evaluation separately. -/
elab "#audit_rtl_proof " target:ident : command => do
  let declName ← liftCoreM <| realizeGlobalConstNoOverloadWithInfo target
  let mut nativeCount := 0
  for ax in ← collectAxioms declName do
    if #[`propext, `Classical.choice, `Quot.sound].contains ax then continue
    let info ← getConstInfo ax
    let args := info.type.getAppArgs
    unless ax.toString.contains "._native.bv_decide.ax" &&
           info.type.isAppOfArity ``Eq 3 && args[0]!.isConstOf ``Bool &&
           args[1]!.isAppOfArity ``Std.Tactic.BVDecide.Reflect.verifyBVExpr 2 &&
           args[2]!.isConstOf ``Bool.true && !info.type.hasFVar && info.levelParams.isEmpty do
      throwError "unexpected axiom in {declName}: {ax}"
    nativeCount := nativeCount + 1
  logInfo m!"audited native LRAT evaluations: {nativeCount}"
