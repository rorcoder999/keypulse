@echo off
rem Starts KeyPulse (asks for admin rights - needed to control the Acer keyboard lights)
start "" pythonw "%~dp0keypulse.py"
