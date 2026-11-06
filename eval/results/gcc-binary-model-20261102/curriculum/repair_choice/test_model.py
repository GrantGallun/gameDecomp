import math
import unittest
import torch

from model import choice_loss, valid_scores, epoch_groups


class ModelTests(unittest.TestCase):
    def test_multilabel_choice_loss_and_gradient(self):
        logits=torch.zeros(4,requires_grad=True)
        loss=choice_loss(logits,[1,3])
        self.assertAlmostEqual(float(loss.detach()),math.log(2),places=6)
        loss.backward()
        self.assertTrue(torch.allclose(logits.grad,torch.tensor([.25,-.25,.25,-.25])))
        with self.assertRaises(ValueError):choice_loss(logits,[])
        with self.assertRaises(ValueError):choice_loss(logits,[4])

    def test_only_actual_choice_token_rows_are_scored(self):
        hidden=torch.tensor([1.,2.],requires_grad=True)
        head=torch.nn.Linear(2,8,bias=False)
        with torch.no_grad():head.weight.copy_(torch.arange(16).reshape(8,2))
        scores=valid_scores(hidden,head,[2,5])
        self.assertTrue(torch.equal(scores,head(hidden)[torch.tensor([2,5])]))
        choice_loss(scores,[0]).backward()
        unused=head.weight.grad[[0,1,3,4,6,7]]
        self.assertEqual(float(unused.abs().sum()),0.)
        self.assertGreater(float(head.weight.grad[[2,5]].abs().sum()),0.)

    def test_pair_order_does_not_depend_on_arm_lengths(self):
        data=[dict(id=str(i),pair_length=100+i,seq=list(range(10+i))) for i in range(19)]
        other=[dict(r,seq=r['seq']*2) for r in data]
        identity=lambda ds:[[r['id'] for r in g] for g in epoch_groups(ds,2)]
        self.assertEqual(identity(data),identity(other))
        self.assertEqual(sorted(x for g in identity(data) for x in g),sorted(r['id'] for r in data))


if __name__=='__main__':unittest.main()
