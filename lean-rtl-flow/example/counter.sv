module counter #(parameter WRAP = 0) (
    input wire clk,
    input wire rst,
    input wire en,
    output reg [1:0] count
);
    // The second configuration is an intentional negative control.
    wire increment = en && (WRAP || count != 2'd3);
    wire [1:0] next_count = rst ? 2'd0 : increment ? count + 2'd1 : count;

    always @(posedge clk)
        count <= next_count;
endmodule
