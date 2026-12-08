"""Regression for descriptive force and moment deviations and strict scoring."""
import unittest

if __package__:
    from .reference_comparison import point_comparison, point_difference
else:
    from reference_comparison import point_comparison, point_difference


class ReferencePointDifference(unittest.TestCase):
    def test_moment_conversion_retains_sign(self):
        result = point_difference("moment", -0.1129848290276167, "N·m", 1.0, "lbf·in")
        self.assertEqual(result, dict(value=-1.0, reference_value=1.0, unit="lbf·in",
                                      delta=-2.0, absolute_delta=2.0, relative_error_ratio=2.0))

    def test_zero_reference_keeps_absolute_difference(self):
        result = point_difference("force", -4.4482216152605, "N", 0, "lbf")
        self.assertEqual(result["delta"], -1.0)
        self.assertEqual(result["absolute_delta"], 1.0)
        self.assertIsNone(result["relative_error_ratio"])

    def test_dimension_mismatch_and_nonfinite_rejected(self):
        with self.assertRaisesRegex(ValueError, "units"):
            point_difference("moment", 1, "lbf", 1, "lbf·in")
        with self.assertRaisesRegex(ValueError, "finite"):
            point_difference("moment", float("nan"), "N·m", 1, "lbf·in")

    def test_descriptive_difference_is_separate_from_scoring(self):
        scope = {
            "model": dict(sha256="a" * 64, configuration="Base", representation="beam"),
            "load_case": dict(analysis_type="linear_static", result_step=1, material="isotropic",
                              restraints=["anchored end"], loads=["end force"], connections=[]),
            "metric": dict(quantity="moment", component="Z", aggregation="joint_couple",
                           sampling="nodal", frame="model_global", region="anchor",
                           surface="not_applicable", value_mode="signed"),
        }
        observation = dict(scope, metric=dict(scope["metric"], unit="N·m"),
                           value=-0.1129848290276167, numerically_valid=True)
        reference = dict(scope, metric=dict(scope["metric"], unit="lbf·in"), value=-1.0,
                         source="Independent beam reference")
        descriptive = point_difference("moment", observation["value"], "N·m", reference["value"], "lbf·in")
        self.assertEqual(descriptive["delta"], 0.0)
        score = point_comparison(observation, reference)
        self.assertEqual(score["compliance"], "indeterminate")
        self.assertIsNone(score["comparison"])
        self.assertEqual([issue["reason"] for issue in score["issues"]], ["missing_tolerance"])

        reference["tolerance"] = dict(unit="lbf·in", absolute=0, relative=0, source="Explicit regression tolerance")
        score = point_comparison(observation, reference)
        self.assertEqual(score["compliance"], "met")
        self.assertEqual(score["comparison"]["delta"], 0.0)

        reference["metric"]["value_mode"] = "magnitude"
        self.assertEqual(point_comparison(observation, reference)["compliance"], "indeterminate")


if __name__ == "__main__":
    unittest.main()
