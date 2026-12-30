"""Stages composed by RelayPipelineV2.

All stages operate on the same runtime, cache, quota and event loop state.
Only the coordinator initializes these resources and runs the worker loops.
"""
