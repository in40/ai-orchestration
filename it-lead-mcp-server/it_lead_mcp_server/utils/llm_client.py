"""
Mock LLM Client for IT Lead MCP Server
Provides LLM functionality for enhanced capabilities
"""
import os
import requests
import json
from typing import Dict, Any, Optional


class MockLlmClient:
    """Mock LLM client that interfaces with the LLM provider"""
    
    def __init__(self, llm_provider_url: str, llm_model: str):
        self.llm_provider_url = llm_provider_url
        self.llm_model = llm_model
    
    def call_llm(self, prompt: str, temperature: float = 0.7, timeout: int = 300) -> str:
        """Call the LLM with the given prompt
        
        Args:
            prompt: The prompt to send to the LLM
            temperature: LLM temperature (0.0-1.0)
            timeout: Request timeout in seconds (default: 300 = 5 minutes for complex planning)
        """
        try:
            headers = {
                "Content-Type": "application/json"
            }

            data = {
                "model": self.llm_model,
                "messages": [
                    {"role": "user", "content": prompt}
                ],
                "temperature": temperature,
                # explicit: the server default (8192) is tiny for reasoning
                # models — reasoning eats the budget and the text comes out empty
                "max_tokens": int(os.environ.get("LLM_MAX_TOKENS", "65536")),
                # usually low; a reasoning model on low effort is enough for
                # planning calls — escalation to high happens on empty output
                "reasoning_effort": os.environ.get("LLM_REASONING_EFFORT", "low"),
            }

            print(f"🔍 Calling LLM with timeout={timeout}s, model={self.llm_model}")
            response = requests.post(self.llm_provider_url, headers=headers, json=data, timeout=timeout)
            print(f"✅ LLM response received, status={response.status_code}")

            if response.status_code == 200:
                result = response.json()
                # Extract the content from the response
                if "choices" in result and len(result["choices"]) > 0:
                    content = result["choices"][0]["message"]["content"]
                    if not (content or "").strip():
                        # empty content from a reasoning model: escalate the
                        # effort once and retry before giving up
                        print("⚠️ LLM returned empty content — retrying with "
                              "reasoning_effort=high")
                        data["reasoning_effort"] = "high"
                        response = requests.post(self.llm_provider_url,
                                                 headers=headers, json=data,
                                                 timeout=timeout)
                        if response.status_code == 200:
                            result = response.json()
                            if "choices" in result and len(result["choices"]) > 0:
                                return result["choices"][0]["message"]["content"]
                    return content
                else:
                    return "LLM response format not recognized"
            else:
                print(f"LLM API call failed with status {response.status_code}: {response.text}")
                return f"LLM call failed: {response.status_code}"

        except Exception as e:
            print(f"Error calling LLM: {e}")
            return f"LLM call failed: {str(e)}"
    
    def evaluate(self, prompt: str) -> Dict[str, Any]:
        """Evaluate content using the LLM"""
        response = self.call_llm(prompt)
        try:
            # Try to parse as JSON if possible
            return json.loads(response)
        except json.JSONDecodeError:
            # If not JSON, return as text
            return {"response": response, "parsed": False}
    
    def generate(self, prompt: str, temperature: float = 0.7) -> str:
        """Generate content using the LLM"""
        return self.call_llm(prompt, temperature=temperature)