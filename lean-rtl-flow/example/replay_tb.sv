module replay_tb;
    reg clk = 0;
    reg rst, en;
    wire [1:0] good_count, bad_count;
    counter #(.WRAP(0)) good (clk, rst, en, good_count);
    counter #(.WRAP(1)) bad  (clk, rst, en, bad_count);

    integer fd, nrst, nen, expected, predicted, before_count, good_next, bad_next;
    integer j, rows = 0, cycle = 0, failures = 0;

    task step(input bit reset_value, input bit enable_value);
        rst = reset_value;
        en = enable_value;
        #5 clk = 1;
        #5 clk = 0;
    endtask

    initial begin
        // Reach each starting count through the external pins, then test the imported row.
        fd = $fopen("rows.txt", "r");
        if (!fd) $fatal(1, "missing transition table");
        while ($fscanf(fd, "%d %d %d %d %d", before_count, nrst, nen, good_next, bad_next) == 5) begin
            step(1, 0);
            for (j = 0; j < before_count; j = j + 1) step(0, 1);
            if (good_count !== before_count[1:0] || bad_count !== before_count[1:0])
                $fatal(1, "starting count is unreachable");
            step(nrst, nen);
            if (good_count !== good_next[1:0] || bad_count !== bad_next[1:0])
                $fatal(1, "RTL disagrees with the extracted row for q=%0d rst=%0d en=%0d", before_count, nrst, nen);
            rows = rows + 1;
        end
        $fclose(fd);
        if (rows != 16) $fatal(1, "incomplete transition table");
        $display("RTL import cross-check: %0d rows per configuration", rows);

        fd = $fopen("witness.txt", "r");
        if (!fd) $fatal(1, "missing witness");
        while ($fscanf(fd, "%d %d %d %d", nrst, nen, expected, predicted) == 4) begin
            step(nrst, nen);
            if (good_count !== expected[1:0] || bad_count !== predicted[1:0])
                $fatal(1, "import/simulation mismatch on edge %0d", cycle + 1);
            if (bad_count !== expected[1:0]) failures = failures + 1;
            cycle = cycle + 1;
            $display("edge=%0d rst=%0d en=%0d spec=%0d good=%0d bad=%0d",
                     cycle, rst, en, expected, good_count, bad_count);
        end
        if (!failures) $fatal(1, "witness produced no observable mismatch");
        $fclose(fd);
        $finish;
    end
endmodule
