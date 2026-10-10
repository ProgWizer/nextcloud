import ast
from pathlib import Path

source = Path(__file__).resolve().parents[1] / 'telegram-redesign-ops' / 'worker.py'
tree = ast.parse(source.read_text(encoding='utf-8'))

class Redact(ast.NodeTransformer):
    def visit_Constant(self, node):
        if isinstance(node.value, str):
            if node.value.startswith(('C:\\', 'C:/')) and '.env' not in node.value:
                return node
            return ast.copy_location(ast.Constant(value='<text>'), node)
        return node

print(ast.unparse(Redact().visit(tree)))
