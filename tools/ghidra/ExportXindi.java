// Headless Ghidra post-script. Export one pseudocode block per xindi ELF entry point.
// Usage: ExportXindi.java addresses.txt output.c
import java.io.BufferedWriter;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;

import ghidra.app.decompiler.DecompInterface;
import ghidra.app.decompiler.DecompileResults;
import ghidra.app.script.GhidraScript;
import ghidra.program.model.address.Address;
import ghidra.program.model.listing.Function;

public class ExportXindi extends GhidraScript {
    @Override
    public void run() throws Exception {
        String[] args = getScriptArgs();
        if (args.length != 2) {
            throw new IllegalArgumentException("Expected ELF address list and output path");
        }
        Address base = currentProgram.getImageBase();
        DecompInterface decompiler = new DecompInterface();
        decompiler.toggleSyntaxTree(false);
        decompiler.toggleCCode(true);
        if (!decompiler.openProgram(currentProgram)) {
            throw new IllegalStateException("Cannot open xindi");
        }
        int count = 0;
        int ok = 0;
        try (BufferedWriter out = Files.newBufferedWriter(Paths.get(args[1]), StandardCharsets.UTF_8)) {
            out.write("/* Ghidra pseudocode for xindi. Image base " + base + " */\n");
            for (String line : Files.readAllLines(Paths.get(args[0]), StandardCharsets.UTF_8)) {
                if (monitor.isCancelled()) {
                    break;
                }
                long va = Long.decode(line.trim());
                Address address = base.add(va);
                Function fn = getFunctionAt(address);
                if (fn == null) {
                    disassemble(address);
                    fn = createFunction(address, null);
                }
                out.write(String.format("\n/* ELF VA 0x%x */\n", va));
                if (fn != null) {
                    DecompileResults result = decompiler.decompileFunction(fn, 90, monitor);
                    if (result.decompileCompleted() && result.getDecompiledFunction() != null) {
                        out.write(result.getDecompiledFunction().getC());
                        ok++;
                    } else {
                        out.write("/* FAILED: " + result.getErrorMessage() + " */\n");
                    }
                } else {
                    out.write("/* FAILED: no function */\n");
                }
                count++;
                if (count <= 100 || count % 250 == 0) {
                    out.flush();
                }
                if (count == 1 || count % 1000 == 0) {
                    println("xindi progress " + ok + "/" + count);
                }
            }
            out.write("/* Successful " + ok + "/" + count + " */\n");
        } finally {
            decompiler.dispose();
        }
        println("xindi completed " + ok + "/" + count);
    }
}
