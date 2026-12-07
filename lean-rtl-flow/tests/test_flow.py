"""End-to-end regressions using the public two-file CLI and real EDA tools."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PROJECT_RTL = ROOT.parent / "edge" / "rtl"


class FlowTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="rtl-flow-test-")
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)

    def file(self, name, body):
        path = self.work / name
        path.write_text(body)
        return path

    def check(self, expected, *args):
        cmd = [sys.executable, ROOT / "verify.py", *args, "--out", self.work]
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=150)
        path = Path(run.stdout.splitlines()[0].removeprefix("Evidence: "))
        report = json.loads((path / "result.json").read_text())
        self.assertEqual((run.returncode, report["status"]),
                         ({"PROVED": 0, "BUG": 1, "BOUNDED": 2, "OPEN": 3}[expected], expected),
                         (run.stdout, run.stderr, report))
        if expected == "PROVED":
            self.assertTrue((path / "kernel-recheck.log").is_file())
        if expected == "BUG":
            self.assertEqual(report.get("lean_witness"), "Witness.mismatch", report)
        return report

    def test_counter_and_negative_control(self):
        files = (ROOT / "example/counter.sv", ROOT / "example/counter.toml")
        self.check("PROVED", *files)
        bad = self.check("BUG", *files, "--param", "WRAP=1")
        self.assertEqual(bad["first_difference"], {"frame": 5, "port": "count", "actual": "00", "expected": "11"})
        shallow = self.check("BOUNDED", *files, "--param", "WRAP=1", "--depth", "2")
        self.assertEqual(shallow["lean_bound"], "Bounded.horizon")

    def test_original_lean_specification(self):
        files = (ROOT / "example/counter.sv", ROOT / "example/CounterSpec.lean")
        for status, extra in [("PROVED", []), ("BUG", ["--param", "WRAP=1"])]:
            with self.subTest(status=status):
                r = self.check(status, *files, *extra)
                self.assertEqual(r["lean_reference_bridge"], "NativeBridge.step_eq")
        rtl = self.file("combo.sv", "module comb(input [2:0] a, input flag, output [2:0] y, output f); assign f=flag; assign y=~a; endmodule")
        spec = self.file("Comb.lean", """namespace Contract
def inputs : List String := ["flag", "a"]
def outputs : List String := ["y", "f"]
def stateBits := 0
def step (q : BitVec 0) (x : BitVec 4) : BitVec 0 × BitVec 4 :=
  (q, BitVec.ofBool (x.getLsbD 0) ++ ~~~(x.extractLsb' 1 3))
end Contract
""")
        self.check("PROVED", rtl, spec)

    def test_multiple_roots_and_multifile_reference(self):
        impl = self.file("both.sv", """module chosen(input a, output y); assign y=a; endmodule
            module unrelated(input a, output y); assign y=~a; endmodule""")
        root = self.file("reference.sv", "module ref_top(input a, output y); feed child(a,y); endmodule")
        leaf = self.file("helper.sv", "module feed(input x, output z); assign z=x; endmodule")
        self.assertIn("unique top", self.check("OPEN", impl, root, "--ref-file", leaf)["reason"])
        self.check("PROVED", impl, root, "--top", "chosen", "--ref-file", leaf)

    def test_hierarchy_include_wide_prose(self):
        self.file("width.svh", "\x60define BUS 32\n")
        leaf = self.file("logic leaf.sv", "\x60include \"width.svh\"\nmodule leaf(input [\x60BUS-1:0] a,b, output [\x60BUS-1:0] v); assign v = a^b; endmodule")
        top = self.file("top.sv", "module outer(input [31:0] a,b, output [31:0] y); leaf u(a,b,y); endmodule")
        # Exercise the supported Chinese equation grammar on a multi-file design.
        spec = self.file("intent.txt", "输出 y 等于 (a & ~b) | (b & ~a)。")
        r = self.check("PROVED", leaf, top, spec, "--top", "outer")
        self.assertEqual(r["specification"], "controlled text")
        self.assertEqual(len(r["input_layout_lsb_first"]), 64)

    def test_independent_state_encodings(self):
        rtl = self.file("binary.sv", """module binary(input clk, rst, output pulse);
          reg [1:0] q;
          always @(posedge clk) if(rst || q==2) q<=0; else q<=q+1'b1;
          assign pulse=(q==2); endmodule""")
        ref = self.file("ring.sv", """module ring(input clk, rst, output pulse);
          reg [2:0] ringbits;
          always @(posedge clk) if(rst) ringbits<=3'b001; else ringbits<={ringbits[1:0],ringbits[2]};
          assign pulse=ringbits[2]; endmodule""")
        r = self.check("PROVED", rtl, ref)
        self.assertEqual(r["state_bits"], [2, 3])
        self.assertEqual(r["proof"]["strategy"], "reachable_pairs")

    def test_async_reset_on_falling_edge(self):
        rtl = self.file("ff.sv", """module ff(input tick, clear_n, din, output reg y);
          always @(negedge tick or negedge clear_n) if(!clear_n) y<=0; else y<=din; endmodule""")
        spec = self.file("ff.toml", """clock="tick"
edge="negedge"
reset="clear_n=0"
state={q=1}
async_reset={q=0}
next={q="din"}
outputs={y="q"}
""")
        r = self.check("PROVED", rtl, spec)
        self.assertEqual(r["clock"], ["tick", "negedge"])
        self.assertEqual(self.check("PROVED", rtl, rtl)["initial_reset"], ["clear_n", 0])

    def test_small_inferred_ram(self):
        rtl = self.file("ram.sv", """module bank(input clk, rst, wr, addr, input [3:0] d, output [3:0] y);
          reg [3:0] m [0:1]; always @(posedge clk) if(rst) begin m[0]<=0; m[1]<=0; end
          else if(wr) m[addr]<=d; assign y=m[addr]; endmodule""")
        ref = self.file("ref.sv", """module slots(input clk, rst, wr, addr, input [3:0] d, output [3:0] y);
          reg [3:0] low,high; always @(posedge clk) begin
          if(rst) begin low<=0; high<=0; end else if(wr && addr) high<=d; else if(wr) low<=d;
          end assign y=addr ? high : low; endmodule""")
        self.check("PROVED", rtl, ref)

    def test_mask_and_vacuity(self):
        rtl = self.file("masked.sv", "module bus(input v, input [3:0] d, output [3:0] y); assign y = v ? d : 0; endmodule")
        spec = self.file("mask.toml", 'outputs={y="d"}\nwhen={y="v"}\n')
        self.assertTrue(self.check("PROVED", rtl, spec)["guard_reachable_within_depth"]["y"])
        spec.write_text('outputs={y="d"}\nwhen={y="0"}\n')
        self.assertIn("never reachable", self.check("OPEN", rtl, spec)["reason"])

    def test_signed_ports_in_markdown_and_plain_equations(self):
        rtl = self.file("signed.sv", "module sign(input signed [1:4] a, output negative); assign negative=a[1]; endmodule")
        md = self.file("intent.md", 'Check the sign bit.\n~~~toml\noutputs={negative="a < 0"}\n~~~\n')
        self.check("PROVED", rtl, md)
        self.check("PROVED", rtl, self.file("intent.txt", "output negative equals a[1]"))

    def test_unsupported_and_uninitialised(self):
        dual = self.file("dual.sv", "module dual(input a,b,d, output reg p,q); always @(posedge a) p<=d; always @(posedge b) q<=d; endmodule")
        ref = self.file("ref.txt", "output p equals d")
        self.assertIn("multiple clock", self.check("OPEN", dual, ref)["reason"])
        dut = self.file("unk.sv", "module unk(input i, output y); assign y=1'bx; endmodule")
        self.assertIn("X/Z", self.check("OPEN", dut, self.file("unk.txt", "output y equals i"))["reason"])
        uninit = self.file("uninit.sv", "module u(input clk,d, output reg y); always @(posedge clk) y<=d; endmodule")
        self.assertIn("not confirmed", self.check("OPEN", uninit, uninit, "--reset", "none")["reason"])

    @unittest.skipUnless(PROJECT_RTL.parent.is_dir(), "requires the external RTL fixtures in edge/rtl")
    def test_existing_project_modules(self):
        for name, spec in [("dram_burst_grant", "dram_grant"), ("bf16_unpack32", "unpack_valid")]:
            with self.subTest(module=name):
                self.check("PROVED", PROJECT_RTL / f"{name}.sv", ROOT / f"example/{spec}.toml")

    @unittest.skipUnless(PROJECT_RTL.parent.is_dir(), "requires the external RTL fixtures in edge/rtl")
    def test_arbiter_boundary_mutation(self):
        source = (PROJECT_RTL / "dram_burst_grant.sv").read_text()
        self.assertEqual(source.count("|| next_phase[4]"), 1)
        mutated = self.file("off_by_one.sv", source.replace("|| next_phase[4]", "|| (next_phase > 5'd16)"))
        r = self.check("BUG", mutated, ROOT / "example/dram_grant.toml")
        self.assertEqual(r["first_difference"], {"frame": 2, "port": "pop_normal", "actual": "1", "expected": "0"})


if __name__ == "__main__":
    unittest.main()
