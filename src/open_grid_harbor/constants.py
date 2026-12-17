LL_LN_CONVERSION_FACTOR = 1.732

# Voltage limits for loads and inverter-based generators (solar, battery)
LOAD_VMINPU = 0.8
LOAD_VMAXPU = 1.2
GENERATOR_VMINPU = 0.8
GENERATOR_VMAXPU = 1.1

# OpenDSS's own defaults (MaxIterations=15, MaxControlIter=10 as of this
# writing) are tuned for small, well-conditioned circuits - a real,
# hand-authored feeder can need far more Newton-Raphson/control-loop passes
# to settle (e.g. a poorly-conditioned zero-sequence reference from a
# floating delta-delta transformer bank), failing to converge under the
# default even though a solution exists. Raised well above what any of this
# driver's own circuits should ever legitimately need, so a real
# non-convergent model still fails fast rather than hanging.
SOLVER_MAX_ITERATIONS = 1000
SOLVER_MAX_CONTROL_ITER = 1000

# GDM equipment classes that intentionally have no dedicated OpenDSS equipment
# mapper (no `<ClassName>Mapper` in open_grid_harbor.writers.opendss.equipment). Unlike
# transformer/line equipment - which OpenDSS represents as a separate, shareable
# "code" object (XfmrCode, LineCode, ...) written by its own mapper - these are
# fully inlined onto the owning component's own OpenDSS object (Load, PVSystem,
# Storage, Capacitor, Vsource) by that component's own mapper. Used to tell an
# expected no-op apart from a genuinely missing equipment mapper.
INLINED_EQUIPMENT_CLASSES = {
    "LoadEquipment",
    "SolarEquipment",
    "BatteryEquipment",
    "CapacitorEquipment",
    "VoltageSourceEquipment",
}
